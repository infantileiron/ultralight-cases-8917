from collections import Counter


def bounded_text(value, label, limit=70):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{label}须为 1–{limit} 字")
    return value.strip()


def bounded_int(value, label, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{label}须在 {lower}–{upper} 之间")
    return value


def effective_minute(query, context):
    return bounded_int(query.get("minute", context.get("minute") or 0), "操作分钟", 0, 10**9)


def hold_active(hold, minute):
    return (
        hold.get("kind") == "reservation" and
        (hold["status"] == "issued" or hold["status"] == "held" and hold["expires"] > minute)
    )


def shortage_losses(records):
    """盘亏登记一经发布即扣减可用余量，同一盘亏单只登记一次，不会重复扣减。"""
    losses = Counter()
    for row in records:
        if row.get("kind") == "shortage":
            for piece in row.get("items", []):
                losses[piece["id"]] += piece["loss"]
    return losses


def physical_stock(records):
    return Counter({row["id"]: row["stock"] for row in records if row.get("kind") == "insert"})


def available_stock(records, minute):
    quantity = physical_stock(records)
    quantity.subtract(shortage_losses(records))
    for hold in records:
        if hold_active(hold, minute):
            quantity.subtract(selection["id"] for selection in hold["allocation"])
    return quantity
