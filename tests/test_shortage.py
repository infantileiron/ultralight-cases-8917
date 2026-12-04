import unittest

from app.domain.contracts import POLICY, RECORDS, ROUTE_A, ROUTE_B
from app.domain.engine import evaluate
from app.domain.shortage import reconfigure_bundles, register_shortage
from app.domain.stock import available_stock
from app.domain.workflow import apply
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER

RIVER = {"routes": [ROUTE_B], "budget_cents": 2200}
BOTH = {"routes": [ROUTE_A, ROUTE_B], "budget_cents": 3100}


def reserve(records, reference, query, minute, context=None):
    payload = {**query, "reference": reference, "minute": minute}
    hold = apply("reserve_bundle", payload, records, POLICY, context or {"actor": "storehouse"})["changes"][0]
    records.append(hold)
    return hold, payload


class ShortageDomainTests(unittest.TestCase):
    def setUp(self):
        self.records = [dict(row) for row in RECORDS]
        self.context = {"actor": "storehouse"}

    def shortage(self, reference, items, minute=310):
        payload = {"reference": reference, "minute": minute, "items": items}
        result = register_shortage(payload, self.records, POLICY, self.context)
        if "changes" in result:
            self.records.append(result["changes"][0])
        return payload, result["response"]

    def reconfigure(self, payload, minute=318):
        result = reconfigure_bundles({**payload, "minute": minute}, self.records, POLICY, self.context)
        for change in result.get("changes", []):
            self.records = [row for row in self.records if row["id"] != change["id"]]
            self.records.append(change)
        return result["response"]

    def hold(self, reservation_id):
        return next(row for row in self.records
                    if row.get("kind") == "reservation" and row["id"] == reservation_id)

    def test_shortage_deducts_search_stock_immediately(self):
        # 先把 F2 两片都预约出去，盘亏一片后 F2 余量转负，river 查配只能改荐 F1。
        reserve(self.records, "O1", RIVER, 300, self.context)
        reserve(self.records, "O2", RIVER, 301, self.context)
        self.assertEqual(available_stock(self.records, 305)["YC-F2"], 0)
        self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        self.assertEqual(available_stock(self.records, 311)["YC-F2"], -1)
        result = evaluate({**RIVER, "minute": 312}, self.records, POLICY, self.context)
        self.assertEqual(result["items"][0]["id"], "YC-F1")

    def test_same_shortage_retried_once_never_double_deducts(self):
        payload, first = self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        stock_after_first = dict(available_stock(self.records, 311))
        replay = register_shortage({**payload, "minute": 312}, self.records, POLICY, self.context)
        self.assertTrue(replay["replayed"])
        self.assertNotIn("changes", replay)
        self.assertEqual(replay["response"]["id"], first["id"])
        self.assertEqual(dict(available_stock(self.records, 313)), stock_after_first)

    def test_shortage_rejects_unknown_model_overdraw_and_reused_reference(self):
        with self.assertRaises(ValueError):
            register_shortage({"reference": "BAD", "minute": 1, "items": [{"id": "NOPE", "loss": 1}]},
                              self.records, POLICY, self.context)
        with self.assertRaises(ValueError):
            register_shortage({"reference": "OVER", "minute": 1, "items": [{"id": "YC-F2", "loss": 9}]},
                              self.records, POLICY, self.context)
        payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        with self.assertRaises(ValueError):
            register_shortage({**payload, "items": [{"id": "YC-F1", "loss": 1}]},
                              self.records, POLICY, self.context)

    def test_affected_hold_pauses_issue_but_unaffected_linings_keep_booking(self):
        # R1 持 F1+F2；另预约一张只用 F1 的单，盘亏 F2 不波及它。
        _, payload_a = reserve(self.records, "R1", BOTH, 300, self.context)
        only_foam_a = {"routes": [{**ROUTE_A, "route": "south"}], "budget_cents": 2200}
        unaffected, payload_b = reserve(self.records, "R2", only_foam_a, 301, self.context)
        self.assertEqual([slot["id"] for slot in unaffected["allocation"]], ["YC-F1"])
        self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        with self.assertRaisesRegex(ValueError, "暂停领用"):
            apply("issue_bundle", {**payload_a, "minute": 314}, self.records, POLICY, self.context)
        issued = apply("issue_bundle", {**payload_b, "minute": 315}, self.records, POLICY, self.context)
        self.assertEqual(issued["response"]["status"], "issued")

    def test_reconfigure_keeps_more_orders_kitted_and_minimizes_model_swaps(self):
        first, _ = reserve(self.records, "C1", RIVER, 300, self.context)
        second, _ = reserve(self.records, "C2", RIVER, 301, self.context)
        payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        response = self.reconfigure(payload)
        self.assertEqual(response["kitted_count"], 2)
        chosen = {row["id"]: [slot["id"] for slot in row["allocation"]]
                  for row in (self.hold(first["id"]), self.hold(second["id"]))}
        flat = [model for allocation in chosen.values() for model in allocation]
        self.assertEqual(sorted(flat), ["YC-F1", "YC-F2"])
        self.assertTrue(all(row["status"] == "held" for row in
                            (self.hold(first["id"]), self.hold(second["id"]))))

    def test_unfilled_order_releases_pieces_but_keeps_original_expiry(self):
        hold, _ = reserve(self.records, "W1", RIVER, 300, self.context)
        original_expiry = hold["expires"]
        # F2 两片全亏、F1 两片全亏：river 只接受 foam，再无可用托衬。
        payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 2}, {"id": "YC-F1", "loss": 2}])
        response = self.reconfigure(payload)
        self.assertEqual(response["waiting"], [hold["id"]])
        updated = self.hold(hold["id"])
        self.assertEqual(updated["status"], "waiting")
        self.assertEqual(updated["allocation"], [])
        self.assertEqual(updated["expires"], original_expiry)
        self.assertEqual([slot["id"] for slot in updated["previous_allocation"]], ["YC-F2"])
        self.assertEqual(available_stock(self.records, 319)["YC-C1"], 1)
        with self.assertRaisesRegex(ValueError, "等待补配"):
            apply("issue_bundle", {"reference": "W1", "minute": 319}, self.records, POLICY, self.context)
        released = apply("release_bundle", {"reference": "W1", "minute": 320},
                         self.records, POLICY, self.context)
        self.assertEqual(released["response"]["status"], "released")

    def test_incomplete_legacy_order_goes_to_manual_review_and_keeps_hold(self):
        hold, payload = reserve(self.records, "M1", RIVER, 300, self.context)
        legacy = {key: value for key, value in hold.items() if key != "request"}
        self.records = [row for row in self.records if row["id"] != hold["id"]] + [legacy]
        loss_payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        response = self.reconfigure(loss_payload)
        self.assertEqual(response["manual_review"], [hold["id"]])
        reviewed = self.hold(hold["id"])
        self.assertTrue(reviewed["review_required"])
        self.assertEqual([slot["id"] for slot in reviewed["allocation"]], ["YC-F2"])
        with self.assertRaisesRegex(ValueError, "暂停领用"):
            apply("issue_bundle", {**payload, "minute": 316}, self.records, POLICY, self.context)

    def test_reconfigure_replay_keeps_confirmed_pairings(self):
        first, _ = reserve(self.records, "C1", RIVER, 300, self.context)
        second, _ = reserve(self.records, "C2", RIVER, 301, self.context)
        payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        first_response = self.reconfigure(payload, minute=315)
        confirmed = {row["id"]: row["allocation"] for row in self.records
                     if row.get("kind") == "reservation"}
        replay = self.reconfigure(payload, minute=316)
        self.assertTrue(replay["replayed"])
        self.assertEqual(sorted(replay["reconfigured"]), sorted(first_response["reconfigured"]))
        self.assertEqual({row["id"]: row["allocation"] for row in self.records
                          if row.get("kind") == "reservation"}, confirmed)

    def test_reconfigure_requires_registered_shortage(self):
        with self.assertRaisesRegex(ValueError, "尚未登记"):
            reconfigure_bundles({"reference": "GHOST", "minute": 1, "items": []},
                                self.records, POLICY, self.context)

    def test_reservation_stores_original_constraints_for_later_reconfigure(self):
        hold, _ = reserve(self.records, "R1", BOTH, 300, self.context)
        self.assertEqual(hold["request"]["budget_cents"], BOTH["budget_cents"])
        self.assertEqual(hold["request"]["routes"], BOTH["routes"])

    def test_reconfigure_respects_original_budget_when_substitute_is_pricier(self):
        tight = {"routes": [ROUTE_B], "budget_cents": 1200}
        hold, _ = reserve(self.records, "T1", tight, 300, self.context)
        self.assertEqual([slot["id"] for slot in hold["allocation"]], ["YC-F2"])
        # F2 全部盘亏后，替代的 F1 单价 1400 超出原预算 1200，只能未配齐等补配。
        payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 2}])
        response = self.reconfigure(payload)
        self.assertEqual(response["waiting"], [hold["id"]])
        self.assertEqual(response["kitted_count"], 0)

    def test_kitted_hold_resumes_issue_after_reconfigure(self):
        hold, payload = reserve(self.records, "K1", RIVER, 300, self.context)
        loss_payload, _ = self.shortage("L1", [{"id": "YC-F2", "loss": 1}])
        # 重配前暂停领用。
        with self.assertRaisesRegex(ValueError, "暂停领用"):
            apply("issue_bundle", {**payload, "minute": 314}, self.records, POLICY, self.context)
        self.reconfigure(loss_payload, minute=316)
        updated = self.hold(hold["id"])
        # 重配配齐后不再暂停，可在原到期时间内领用。
        issued = apply("issue_bundle", {**payload, "minute": 317}, self.records, POLICY, self.context)
        self.assertEqual(issued["response"]["status"], "issued")
        self.assertEqual(issued["response"]["allocation"], updated["allocation"])

    def test_multiple_shortages_accumulate_and_each_is_idempotent(self):
        first_payload, first = self.shortage("LA", [{"id": "YC-F2", "loss": 1}], minute=308)
        second_payload, second = self.shortage("LB", [{"id": "YC-F2", "loss": 1}], minute=309)
        self.assertNotEqual(first["id"], second["id"])
        # 两张盘亏单各亏一片，F2 共扣减两片。
        self.assertEqual(available_stock(self.records, 311)["YC-F2"],
                         next(r["stock"] for r in RECORDS if r["id"] == "YC-F2") - 2)
        # 各自重放都不重复扣减。
        replay_a = register_shortage(first_payload, self.records, POLICY, self.context)
        replay_b = register_shortage(second_payload, self.records, POLICY, self.context)
        self.assertTrue(replay_a["replayed"] and replay_b["replayed"])
        self.assertEqual(available_stock(self.records, 312)["YC-F2"],
                         next(r["stock"] for r in RECORDS if r["id"] == "YC-F2") - 2)


class ShortageServiceTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()

    def operate(self, command, payload, key, actor=PUBLISHER):
        body = {"command": command, "payload": payload, "expected_generation": self.generation}
        result = self.edit("operate", body, key, actor)
        # 幂等重放不产生新发布，generation 不变；正常写操作会推进游标。
        self.generation = result["generation"]
        return result

    def test_shortage_and_reconfigure_flow_through_operate(self):
        reserve_body = {"command": "reserve_bundle",
                        "payload": {**BOTH, "reference": "SR1", "minute": 330},
                        "expected_generation": self.generation}
        reserved = self.edit("operate", reserve_body, "reserve-sr1")
        self.generation = reserved["generation"]
        self.assertEqual(reserved["response"]["status"], "held")
        shortage = {"reference": "SL1", "minute": 340, "items": [{"id": "YC-F2", "loss": 1}]}
        registered = self.operate("register_shortage", shortage, "loss-sl1")
        self.assertIn(reserved["response"]["id"], registered["response"]["affected_reservations"])

        # 盘亏单在领域层按流水号幂等：重放同一盘亏负载不再次扣减、不产生新记录。
        replay = self.operate("register_shortage", shortage, "loss-sl1-replay")
        self.assertEqual(replay["response"]["id"], registered["response"]["id"])
        self.assertTrue(replay["response"]["reference"] == shortage["reference"])

        reconfigured = self.operate("reconfigure_bundles", {**shortage, "minute": 350}, "rec-sl1")
        self.assertEqual(reconfigured["response"]["kitted_count"], 1)
        self.assertEqual(reconfigured["response"]["waiting"], [])
        live = self.catalog.search(VIEWER, {**RIVER, "minute": 351})
        self.assertTrue(live["items"])

    def test_editor_may_run_workflow_commands(self):
        shortage = {"reference": "SL2", "minute": 340, "items": [{"id": "YC-F2", "loss": 1}]}
        result = self.operate("register_shortage", shortage, "loss-sl2", actor=EDITOR)
        self.assertEqual(result["response"]["reference"], "SL2")

    def test_issued_reservation_is_not_touched_by_reconfigure(self):
        reserved = self.operate("reserve_bundle", {**RIVER, "reference": "SR2", "minute": 330},
                                "reserve-sr2")
        self.operate("issue_bundle", {"reference": "SR2", "minute": 335}, "issue-sr2")
        shortage = {"reference": "SL3", "minute": 340, "items": [{"id": "YC-F2", "loss": 1}]}
        registered = self.operate("register_shortage", shortage, "loss-sl3")
        self.assertNotIn(reserved["response"]["id"], registered["response"]["affected_reservations"])
        response = self.operate("reconfigure_bundles", {**shortage, "minute": 350}, "rec-sl3")["response"]
        self.assertEqual(response["affected_count"], 0)
        self.assertTrue(response["replayed"])


if __name__ == "__main__":
    unittest.main()
