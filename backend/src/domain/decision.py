"""Handoff criterion for 社区车队车圈校正工位排程."""


RULE = {"metric": 'holdout_bench_mae_min', "operator": '<=', "threshold": 8,
        "success_action": 'reserve_wheel_truing_benches', "fallback_action": 'reinspect_wheel_geometry'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
