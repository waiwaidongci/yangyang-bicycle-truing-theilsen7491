"""Make a reservation shortlist for the shop's two kinds of truing stand."""

from collections import Counter


def plan(records, capacity: int) -> dict:
    routine = sorted(
        (row for row in records if not row["review"]),
        key=lambda row: (row["due_hours"], row["reservation_minutes"], row["id"]),
    )
    items = routine[:capacity]
    counts = Counter(row["bench_kind"] for row in items)
    return {
        "capacity_unit": "wheel_reservations",
        "items": items,
        "bench_type_counts": dict(sorted(counts.items())),
        "reserved_minutes": sum(row["reservation_minutes"] for row in items),
        "deferred_due_to_capacity": len(routine) - len(items),
        "measurement_recheck_ids": sorted(row["id"] for row in records if row["review"]),
    }
