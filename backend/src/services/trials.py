"""Trial workflow orchestration: transactions, ledger recomputation and audit."""

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from src.database import pool
from src.domain import trial
from src.errors import Problem
from src.models import audit, trials as store
from src.services import exports


def json_safe(value):
    """Convert PostgreSQL/pydantic-ish values to JSON-native data."""
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, (UUID,)):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _now():
    return datetime.now(timezone.utc)


def _trial_or_404(conn, trial_id):
    trial_row = store.retrieve(conn, trial_id)
    if trial_row is None:
        raise Problem(404, "trial_missing", "配对试验不存在。")
    return trial_row


def _order_or_404(conn, order_no, trial_id=None):
    order = store.get_order_by_no(conn, order_no)
    if order is None or (trial_id is not None and str(order["trial_id"]) != str(trial_id)):
        raise Problem(404, "order_missing", f"新法单 {order_no} 不存在。")
    return order


def _resolve_rims(data):
    """From an approved release (获批估时) or explicit rim estimates."""
    if data.rims:
        return [
            {
                "rim_id": item.rim_id,
                "bench_kind": item.bench_kind,
                "estimate_minutes": item.estimate_minutes,
                "out_of_range": item.out_of_range,
            }
            for item in data.rims
        ], data.run_id, None
    release = exports.publication(data.run_id)
    rims = [
        {
            "rim_id": row["id"],
            "bench_kind": row["bench_kind"],
            "estimate_minutes": row["predicted_bench_minutes"],
            "out_of_range": bool(row.get("review")),
        }
        for row in release["artifact"]["records"]
    ]
    return rims, data.run_id, release["dataset_id"]


def detail(conn, trial_row):
    trial_id = trial_row["id"]
    rims = store.list_rims(conn, trial_id)
    events = store.list_permission_events(conn, trial_id)
    orders = store.list_orders(conn, trial_id)
    switches = store.list_switches(conn, trial_id)
    entries = store.list_work_entries(conn, trial_id)
    permission = trial.current_permission(events, _now())
    return json_safe({
        "id": trial_id,
        "name": trial_row["name"],
        "state": trial_row["state"],
        "seed": trial_row["seed"],
        "missing_hours_low": float(trial_row["missing_hours_low"]),
        "missing_hours_high": float(trial_row["missing_hours_high"]),
        "source_run_id": trial_row["source_run_id"],
        "dataset_id": trial_row["dataset_id"],
        "design": trial_row["design"],
        "report": trial_row["report"],
        "permission": permission,
        "rims": rims,
        "switch_events": switches,
        "work_entries": entries,
        "orders": orders,
        "review_items": [order for order in orders if order["status"] == trial.ORDER_REVIEW],
        "created_at": trial_row["created_at"],
        "updated_at": trial_row["updated_at"],
    })


def get_detail(trial_id):
    with pool.connection() as conn:
        trial_row = _trial_or_404(conn, trial_id)
        return detail(conn, trial_row)


def list_trials(limit, offset):
    with pool.connection() as conn:
        rows = store.latest(conn, limit, offset)
        return json_safe(rows)


def create_trial(data, actor_id):
    rims, run_id, dataset_id = _resolve_rims(data)
    try:
        design = trial.design_trial(
            rims, seed=data.seed,
        )
        trial.missing_bounds(data.missing_hours_low, data.missing_hours_high)
    except trial.TrialRuleError as exc:
        raise Problem(422, exc.code, exc.message) from None

    with pool.connection() as conn:
        existing = store.get_by_name(conn, data.name)
        if existing is not None:
            raise Problem(409, "trial_name_conflict", "试验名称已存在，请换一个名称。")
        row = store.insert_trial(
            conn, name=data.name, source_run_id=run_id, dataset_id=dataset_id,
            seed=data.seed, missing_low_hours=data.missing_hours_low,
            missing_high_hours=data.missing_hours_high, design=design, actor_id=actor_id,
        )
        if row is None:  # race on unique name
            raise Problem(409, "trial_name_conflict", "试验名称已存在，请换一个名称。")
        trial_id = row["id"]
        out_of_range = {item["rim_id"]: item["out_of_range"] for item in rims}
        store.insert_rims(conn, trial_id, design["assignment_rows"], out_of_range)
        audit.record(conn, actor_id, "trial.created", trial_id, {
            "name": data.name, "pairs": design["pair_count"],
            "unpaired": [u["rim_id"] for u in design["unpaired"]],
            "seed": data.seed, "source_run_id": str(run_id) if run_id else None,
        })
        saved = store.retrieve(conn, trial_id)
        return detail(conn, saved)


def _switch_payload(conn, trial_id):
    return [
        {"rim_id": e["rim_id"], "to_method": e["to_method"], "at": e["at"], "note": e["note"]}
        for e in store.list_switches(conn, trial_id)
    ]


def _recompute(conn, trial_row, *, reason, ref=None):
    """按最新工时台账与换法记录重算门槛，并折叠许可事件/状态翻转。"""
    trial_id = trial_row["id"]
    design = trial_row["design"]
    minutes = store.latest_minutes_map(conn, trial_id)
    missing_hours = (
        float(trial_row["missing_hours_low"]),
        float(trial_row["missing_hours_high"]),
    )
    evaluation = trial.evaluate_trial(
        design, minutes, _switch_payload(conn, trial_id), missing_hours=missing_hours,
    )
    released = bool(evaluation["gate"]["released"])
    current_active = trial_row["state"] == "active"
    now = _now()
    edge = trial.permission_edge(current_active, released, now, reason=reason, ref=ref)
    new_state = trial_row["state"]
    if edge is not None:
        store.insert_permission_event(
            conn, trial_id=trial_id, event_type=edge["type"], at=now,
            reason=edge["reason"], ref=edge.get("ref"),
        )
        new_state = "active" if released else "halted"
        audit.record(conn, trial_row["created_by"],
                     "trial.permission_granted" if released else "trial.permission_revoked",
                     trial_id, {"lower_bound_minutes": evaluation["gate"]["lower_bound_minutes"],
                                "reason": reason, "ref": ref})
    store.save_report_and_state(conn, trial_id, evaluation, new_state)
    return evaluation, edge, new_state


def add_work_records(trial_id, data, actor_id):
    with pool.connection() as conn:
        trial_row = _trial_or_404(conn, trial_id)
        for item in data.records:
            if store.get_rim(conn, trial_id, item.rim_id) is None:
                raise Problem(422, "rim_not_in_trial", f"车圈 {item.rim_id} 不在本试验配对中。")
            store.insert_work_entry(
                conn, trial_id=trial_id, rim_id=item.rim_id, kind="return",
                minutes=item.minutes, previous_minutes=None, note=item.note or "",
                actor_id=actor_id,
            )
        audit.record(conn, actor_id, "trial.work_returned", trial_id,
                     {"count": len(data.records)})
        evaluation, edge, _ = _recompute(conn, store.retrieve(conn, trial_id),
                                         reason="work_hours_returned", ref="work-records")
        return {"detail": detail(conn, store.retrieve(conn, trial_id)),
                "gate": evaluation["gate"], "permission_edge": edge}


def add_corrections(trial_id, data, actor_id):
    with pool.connection() as conn:
        trial_row = _trial_or_404(conn, trial_id)
        corrections = []
        for item in data.corrections:
            rim = store.get_rim(conn, trial_id, item.rim_id)
            if rim is None:
                raise Problem(422, "rim_not_in_trial", f"车圈 {item.rim_id} 不在本试验配对中。")
            previous = store.current_entry(conn, trial_id, item.rim_id)
            previous_minutes = float(previous["minutes"]) if previous else None
            store.insert_work_entry(
                conn, trial_id=trial_id, rim_id=item.rim_id, kind="correction",
                minutes=item.minutes, previous_minutes=previous_minutes,
                note=item.note, actor_id=actor_id,
            )
            corrections.append({"rim_id": item.rim_id,
                                "previous_minutes": previous_minutes,
                                "new_minutes": item.minutes})
        audit.record(conn, actor_id, "trial.correction_recorded", trial_id,
                     {"corrections": corrections})
        evaluation, edge, _ = _recompute(conn, store.retrieve(conn, trial_id),
                                         reason="late_work_hours_correction",
                                         ref="corrections")
        if edge and edge["type"] == trial.PERMISSION_REVOKE:
            audit.record(conn, actor_id, "trial.orders_issuance_stopped", trial_id,
                         {"lower_bound_minutes": evaluation["gate"]["lower_bound_minutes"]})
        return {"detail": detail(conn, store.retrieve(conn, trial_id)),
                "gate": evaluation["gate"], "permission_edge": edge,
                "corrections": corrections}


def add_switches(trial_id, data, actor_id):
    with pool.connection() as conn:
        trial_row = _trial_or_404(conn, trial_id)
        for item in data.switches:
            rim = store.get_rim(conn, trial_id, item.rim_id)
            if rim is None:
                raise Problem(422, "rim_not_in_trial", f"车圈 {item.rim_id} 不在本试验配对中。")
            store.insert_switch(
                conn, trial_id=trial_id, rim_id=item.rim_id,
                from_method=rim["assigned_method"], to_method=item.to_method,
                at=item.at or _now(), note=item.note or "", actor_id=actor_id,
            )
            # 同一轮以最后一条切换为准；实际做法只影响参考分析，不影响 ITT 门槛。
            latest_for_rim = conn.execute(
                "SELECT * FROM trial_switch_events WHERE trial_id=%s AND rim_id=%s "
                "ORDER BY id DESC LIMIT 1",
                (trial_id, item.rim_id),
            ).fetchone()
            switch_count = conn.execute(
                "SELECT count(*) AS n FROM trial_switch_events WHERE trial_id=%s AND rim_id=%s",
                (trial_id, item.rim_id),
            ).fetchone()["n"]
            store.update_rim_actual(conn, trial_id, item.rim_id,
                                    latest_for_rim["to_method"], switched=switch_count > 0)
        audit.record(conn, actor_id, "trial.method_switched", trial_id,
                     {"switches": [s.rim_id for s in data.switches]})
        evaluation, _, _ = _recompute(conn, store.retrieve(conn, trial_id),
                                      reason="method_switch_recorded", ref="switches")
        return {"detail": detail(conn, store.retrieve(conn, trial_id)),
                "gate": evaluation["gate"]}


def issue_orders(trial_id, data, actor_id):
    with pool.connection() as conn:
        trial_row = _trial_or_404(conn, trial_id)
        events = store.list_permission_events(conn, trial_id)
        now = _now()
        try:
            trial.ensure_issuable(events, now)
        except trial.TrialRuleError as exc:
            raise Problem(409, exc.code, exc.message) from None
        code = str(trial_id).replace("-", "")[:8].upper()
        created = []
        for rim_id in data.rim_ids:
            rim = store.get_rim(conn, trial_id, rim_id)
            if rim is None:
                raise Problem(422, "rim_not_in_trial", f"车圈 {rim_id} 不在本试验配对中。")
            if rim["assigned_method"] != trial.METHOD_NEW:
                raise Problem(422, "only_new_method_rims",
                              f"车圈 {rim_id} 抽签分到旧法，不开新法单。")
            # 每枚新法轮至多一张单；已存在则原样返回，保证批量重复提交幂等。
            already = conn.execute(
                "SELECT * FROM trial_orders WHERE trial_id=%s AND rim_id=%s",
                (trial_id, rim_id),
            ).fetchone()
            if already is not None:
                created.append(already)
                continue
            seq = store.order_count(conn, trial_id) + 1
            order_no = trial.format_order_no(code, seq)
            order = trial.create_order(
                order_no, str(trial_id), rim["pair_id"], rim_id, now,
                created_by=actor_id, events=events,
            )
            order["issued_at"] = now
            store.insert_order(conn, order)
            created.append(store.get_order_by_no(conn, order_no))
        audit.record(conn, actor_id, "trial.orders_issued", trial_id,
                     {"rim_ids": data.rim_ids, "order_nos": [o["order_no"] for o in created]})
        return {"orders": json_safe(created), "detail": detail(conn, store.retrieve(conn, trial_id))}


def claim_order(trial_id, order_no, actor_id):
    with pool.connection() as conn:
        order = _order_or_404(conn, order_no, trial_id)
        try:
            updated = trial.claim_order(order, _now())
        except trial.TrialRuleError as exc:
            raise Problem(409, exc.code, exc.message) from None
        updated["claimed_at"] = _now()
        store.save_order(conn, updated)
        audit.record(conn, actor_id, "trial.order_claimed", order_no,
                     {"trial_id": str(trial_id)})
        return json_safe(store.get_order_by_no(conn, order_no))


def sync_starts(trial_id, data, actor_id):
    with pool.connection() as conn:
        trial_row = _trial_or_404(conn, trial_id)
        events = store.list_permission_events(conn, trial_id)
        merged_at = data.merged_at or _now()
        decisions = []
        updated_orders = []
        for report in data.starts:
            order = _order_or_404(conn, report.order_no, trial_id)
            try:
                started = trial.start_order(
                    order, report.started_at, offline=report.offline,
                )
                reconciled = trial.reconcile_order(started, events, merged_at=merged_at)
            except trial.TrialRuleError as exc:
                raise Problem(422, exc.code, exc.message) from None
            persisted = reconciled["order"]
            for key in ("claimed_at", "started_at", "reconciled_at", "reviewed_at"):
                if persisted.get(key) is not None and not isinstance(persisted[key], datetime):
                    persisted[key] = trial.to_utc(persisted[key])
            if persisted.get("reviewed_by"):
                persisted["reviewed_by"] = UUID(str(persisted["reviewed_by"]))
            store.save_order(conn, persisted)
            decisions.append(reconciled["decision"])
            updated_orders.append(store.get_order_by_no(conn, report.order_no))
        review_ids = [d["order_no"] for d in decisions if d["outcome"] == trial.ORDER_REVIEW]
        confirmed = [d["order_no"] for d in decisions if d["outcome"] == trial.ORDER_CONFIRMED]
        audit.record(conn, actor_id, "trial.offline_merge", trial_id,
                     {"merged": len(decisions), "confirmed": confirmed, "review": review_ids})
        return json_safe({
            "merge": {
                "merged_count": len(decisions),
                "confirmed_orders": confirmed,
                "review_order_ids": review_ids,
                "results": decisions,
            },
            "orders": updated_orders,
            "detail": detail(conn, store.retrieve(conn, trial_id)),
        })


def resolve_review(trial_id, order_no, data, actor_id):
    with pool.connection() as conn:
        order = _order_or_404(conn, order_no, trial_id)
        try:
            updated = trial.resolve_review(
                order, data.decision, data.note, reviewer_id=actor_id, at=_now(),
            )
        except trial.TrialRuleError as exc:
            raise Problem(422 if exc.code == "bad_review_note" else 409, exc.code, exc.message) from None
        updated["reviewed_at"] = _now()
        updated["reviewed_by"] = actor_id if isinstance(actor_id, UUID) else UUID(str(actor_id))
        store.save_order(conn, updated)
        audit.record(conn, actor_id, "trial.review_resolved", order_no,
                     {"trial_id": str(trial_id), "decision": data.decision})
        return json_safe(store.get_order_by_no(conn, order_no))
