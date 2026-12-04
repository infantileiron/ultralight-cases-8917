from collections import Counter
from hashlib import sha256
from itertools import product
import json

from .engine import option_groups, parse_query
from .stock import available_stock, bounded_int, bounded_text, effective_minute, hold_active, physical_stock, shortage_losses

# 联合穷举的节点预算：单运线型号与每单路线数都有上限，正常业务规模远低于该值。
SEARCH_NODE_BUDGET = 200_000
MAX_SHORTAGE_ITEMS = 50


def _digest(prefix, parts):
    return prefix + sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:24]


def shortage_identity(payload):
    reference = bounded_text(payload.get("reference"), "盘亏流水", 96)
    return _digest("YC-LOSS-", [reference]), reference


def _shortage_items(payload, physical):
    raw = payload.get("items")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SHORTAGE_ITEMS:
        raise ValueError(f"盘亏须申报 1–{MAX_SHORTAGE_ITEMS} 个缺片型号")
    items, seen = [], set()
    for piece in raw:
        if not isinstance(piece, dict):
            raise ValueError("盘亏条目须为对象")
        model_id = bounded_text(piece.get("id"), "盘亏型号", 80)
        if model_id in seen:
            raise ValueError("同一盘亏单内型号不可重复")
        seen.add(model_id)
        loss = bounded_int(piece.get("loss"), "盘亏数量", 1, 10**6)
        if model_id not in physical:
            raise ValueError("盘亏型号不在库存目录内")
        items.append({"id": model_id, "loss": loss})
    return items


def register_shortage(payload, records, policy, context):
    minute = effective_minute(payload, context)
    key, reference = shortage_identity(payload)
    existing = next((row for row in records if row.get("kind") == "shortage" and row["id"] == key), None)
    if existing is not None:
        # 同一张盘亏单重试：核对内容一致后原样返回，不再次扣减库存。
        same = payload.get("items")
        if same is not None and existing["items"] != _shortage_items(payload, physical_stock(records)):
            raise ValueError("盘亏流水已用于不同内容，请更换流水号")
        return {"response": existing, "replayed": True}
    physical = physical_stock(records)
    items = _shortage_items(payload, physical)
    losses = Counter(shortage_losses(records))
    for piece in items:
        losses[piece["id"]] += piece["loss"]
        if losses[piece["id"]] > physical[piece["id"]]:
            raise ValueError("盘亏数量超过该型号的整片库存")
    shortage = {"id": key, "kind": "shortage", "reference": reference, "minute": minute,
                "items": items, "status": "registered"}
    affected = sorted(hold["id"] for hold in records
                      if hold.get("kind") == "reservation" and hold["status"] in {"held", "waiting"}
                      and hold_active(hold, minute)
                      and any(any(selection["id"] == piece["id"] for selection in hold["allocation"])
                              for piece in items))
    response = {**shortage, "affected_reservations": affected}
    return {"changes": [shortage], "response": response}


def _model_counts(allocation):
    return Counter(selection["id"] for selection in allocation)


def _changed_slots(old_allocation, new_allocation):
    # 按路线逐格比对：换了型号的路线数即“换型号”处数。
    return sum(1 for old, new in zip(old_allocation, new_allocation) if old["id"] != new["id"])


def _reservation_request(hold):
    request = hold.get("request")
    if not isinstance(request, dict):
        return None
    if not isinstance(request.get("routes"), list) or not request["routes"]:
        return None
    if "budget_cents" not in request:
        return None
    return request


def _candidate_bundles(hold, records, policy, minute, pool):
    request = _reservation_request(hold)
    if request is None:
        return None
    routes, budget = parse_query(request)
    groups, _ = option_groups(records, routes, policy, minute, stock=Counter(pool))
    if any(not group for group in groups):
        return []
    old_counts = _model_counts(hold["allocation"])
    bundles = []
    for allocation in product(*groups):
        required = _model_counts(allocation)
        cents = sum(selection["price_cents"] for selection in allocation)
        if cents > budget or any(count > pool[model_id] for model_id, count in required.items()):
            continue
        changed = _changed_slots(hold["allocation"], allocation)
        replaced = sum(max(0, count - old_counts.get(model_id, 0)) for model_id, count in required.items())
        weight = sum(selection["weight_g"] for selection in allocation)
        identifier = "+".join(selection["id"] for selection in allocation)
        bundles.append({
            "allocation": list(allocation), "total_price_cents": cents, "total_weight_g": weight,
            "id": identifier, "changed_slots": changed, "replaced_models": replaced,
            "key": (changed, replaced, cents, weight, identifier),
        })
    bundles.sort(key=lambda bundle: bundle["key"])
    return bundles


def _joint_assignment(entries, pool):
    """联合穷举：先最大化配齐单数，平手最小化换型号处数，再以换型号量、金额、重量、型号序列兜底。"""
    best = {"score": None, "picks": {}}
    state = {"nodes": 0}

    def dive(index, remaining, kitted, changes, replaced, cents, weight, ids, picks):
        state["nodes"] += 1
        if state["nodes"] > SEARCH_NODE_BUDGET:
            raise ValueError("受影响预约过多，联合重配超出穷举预算，请分批处理盘亏")
        if index == len(entries):
            score = (-kitted, changes, replaced, cents, weight, tuple(ids))
            if best["score"] is None or score < best["score"]:
                best["score"] = score
                best["picks"] = dict(picks)
            return
        # 上界剪枝：即便剩余预约全部配齐也无法超过当前配齐数。
        if best["score"] is not None and kitted + (len(entries) - index) < -best["score"][0]:
            return
        hold, bundles = entries[index]
        for bundle in bundles:
            required = _model_counts(bundle["allocation"])
            if any(count > remaining[model_id] for model_id, count in required.items()):
                continue
            for model_id, count in required.items():
                remaining[model_id] -= count
            picks[hold["id"]] = bundle
            dive(index + 1, remaining, kitted + 1, changes + bundle["changed_slots"],
                 replaced + bundle["replaced_models"], cents + bundle["total_price_cents"],
                 weight + bundle["total_weight_g"], ids + [bundle["id"]], picks)
            for model_id, count in required.items():
                remaining[model_id] += count
            del picks[hold["id"]]
        # 该单暂不配齐：腾出原占余片，保留原到期时间等补配。
        dive(index + 1, remaining, kitted, changes, replaced, cents, weight, ids, picks)

    dive(0, Counter(pool), 0, 0, 0, 0, 0, [], {})
    return best["picks"]


def _reservation_models(hold):
    # waiting 单已腾空，按留底的原搭配判断是否曾受盘亏影响。
    source = hold["allocation"] if hold["allocation"] else hold.get("previous_allocation", [])
    return {selection["id"] for selection in source}


def _empty_report(key, reference):
    return {"shortage": key, "reference": reference, "replayed": True,
            "reconfigured": [], "waiting": [], "manual_review": [],
            "affected_count": 0, "kitted_count": 0, "changes": []}


def reconfigure_bundles(payload, records, policy, context):
    minute = effective_minute(payload, context)
    key, reference = shortage_identity(payload)
    shortage = next((row for row in records if row.get("kind") == "shortage" and row["id"] == key), None)
    if shortage is None:
        raise ValueError("盘亏单尚未登记，无法重配")
    shortage_models = {piece["id"] for piece in shortage["items"]}
    # 已领用（issued）单已交付，不参与重新分配；只处理 held/waiting 的未领用预约。
    active_holds = [row for row in records
                    if row.get("kind") == "reservation" and row["status"] in {"held", "waiting"}
                    and hold_active(row, minute)]
    # 已处理单凭 shortages 标记认定（换型后现搭配可能已不含缺片型号）；
    # 未处理单按当前/原占用型号是否落在盘亏型号内认定。
    affected = [hold for hold in active_holds
                if key in hold.get("shortages", []) or _reservation_models(hold) & shortage_models]
    if not affected:
        return {"response": _empty_report(key, reference), "replayed": True}

    processed = [hold for hold in affected if key in hold.get("shortages", [])]
    pending = [hold for hold in affected if key not in hold.get("shortages", [])]
    # 同盘亏单重试：已确认的搭配一律不改换，直接回读当前归类。
    if not pending:
        return {"response": {
            "shortage": key, "reference": reference, "replayed": True,
            "reconfigured": [hold["id"] for hold in processed if hold["status"] == "held"],
            "waiting": [hold["id"] for hold in processed if hold["status"] == "waiting"],
            "manual_review": [hold["id"] for hold in processed if hold.get("review_required")],
            "affected_count": len(processed), "kitted_count":
            sum(1 for hold in processed if hold["status"] == "held"),
            "changes": []}, "replayed": True}

    pool = available_stock(records, minute)
    # 受影响预约原占的整片回到可分配池，统一重排；其余预约的占用保持不动。
    for hold in affected:
        if hold["allocation"]:
            pool.update(_model_counts(hold["allocation"]))

    entries, review = [], []
    for hold in sorted(pending, key=lambda row: row["id"]):
        bundles = _candidate_bundles(hold, records, policy, minute, pool)
        if bundles is None:
            review.append(hold)
        else:
            entries.append((hold, bundles))

    picks = _joint_assignment(entries, pool)

    changes, reconfigured, waiting = [], [], []
    for hold, bundles in entries:
        bundle = picks.get(hold["id"])
        prior_shortages = list(hold.get("shortages", []))
        if key not in prior_shortages:
            prior_shortages.append(key)
        if bundle is None:
            updated = {**hold, "status": "waiting", "allocation": [], "total_price_cents": 0,
                       "shortages": prior_shortages, "paused_minute": minute,
                       "previous_allocation": hold["allocation"]}
            waiting.append(hold["id"])
        else:
            updated = {**hold, "status": "held", "allocation": bundle["allocation"],
                       "total_price_cents": bundle["total_price_cents"], "shortages": prior_shortages,
                       "reconfigured_minute": minute}
            reconfigured.append(hold["id"])
        changes.append(updated)
    manual_review = []
    for hold in review:
        prior_shortages = list(hold.get("shortages", []))
        if key not in prior_shortages:
            prior_shortages.append(key)
        # 条件不全：原占用不释放，挂库管核对队列并暂停领用。
        changes.append({**hold, "review_required": True, "shortages": prior_shortages,
                        "paused_minute": minute})
        manual_review.append(hold["id"])

    response = {"shortage": key, "reference": reference, "replayed": False,
                "reconfigured": sorted(reconfigured), "waiting": sorted(waiting),
                "manual_review": sorted(manual_review),
                "kitted_count": len(reconfigured), "affected_count": len(affected),
                "changes": sorted(hold["id"] for hold in changes)}
    return {"changes": changes, "response": response}


def issue_blocked(hold, records, minute):
    """受盘亏影响且尚未完成重配/核对的旧单暂停领用。"""
    if not hold_active(hold, minute) or hold.get("kind") != "reservation":
        return None
    # 库管核对队列在人工确认前持续暂停领用。
    if hold.get("review_required"):
        return hold.get("shortages", ["manual-review"])[-1]
    held_models = _reservation_models(hold)
    for row in records:
        if row.get("kind") != "shortage":
            continue
        if held_models & {piece["id"] for piece in row["items"]} \
                and row["id"] not in hold.get("shortages", []):
            return row["id"]
    return None
