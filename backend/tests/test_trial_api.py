"""HTTP contract tests for /api/trials with an in-memory service double.

The real service layer is PostgreSQL-backed; these tests exercise routing,
pydantic validation, role gates, problem envelopes and the end-to-end
governance flow through the FastAPI app. The rule semantics themselves are
covered exhaustively in test_trial_domain.py.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from src.app import app
from src.errors import Problem
from src.security import current_user
from src.services import trials as trial_service_module
from src.domain import trial

UTC = timezone.utc


class FakeTrialService:
    """In-memory implementation of the trial service surface used by routes."""

    def __init__(self):
        self.trials = {}
        self.names = {}

    # -- helpers ---------------------------------------------------------
    def _get(self, trial_id):
        key = str(trial_id)
        if key not in self.trials:
            raise Problem(404, "trial_missing", "配对试验不存在。")
        return self.trials[key]

    def _detail(self, t):
        now = datetime.now(UTC).isoformat()
        return {
            "id": t["id"], "name": t["name"], "state": t["state"], "seed": t["seed"],
            "missing_hours_low": t["mlow"], "missing_hours_high": t["mhigh"],
            "source_run_id": None, "dataset_id": None,
            "design": t["design"], "report": t["report"],
            "permission": trial.current_permission(t["events"], now),
            "rims": [
                {"rim_id": r["rim_id"], "pair_id": r["pair_id"], "bench_kind": r["bench_kind"],
                 "assigned_method": r["assigned_method"], "actual_method": r["assigned_method"],
                 "switched": False}
                for r in t["design"]["assignment_rows"]
            ],
            "switch_events": t["switches"], "work_entries": t["entries_list"],
            "orders": list(t["orders"].values()),
            "review_items": [o for o in t["orders"].values()
                             if o["status"] == trial.ORDER_REVIEW],
            "created_at": t["created_at"], "updated_at": now,
        }

    def _recompute(self, t, reason, ref=None):
        minutes = {}
        for rim_id, entries in t["entries"].items():
            if entries:
                minutes[rim_id] = entries[-1]["minutes"]
        evaluation = trial.evaluate_trial(
            t["design"], minutes, t["switches"],
            missing_hours=(t["mlow"], t["mhigh"]),
        )
        released = evaluation["gate"]["released"]
        edge = trial.permission_edge(t["state"] == "active", released, datetime.now(UTC),
                                     reason=reason, ref=ref)
        if edge:
            t["events"].append(edge)
            t["state"] = "active" if released else "halted"
        t["report"] = evaluation
        return evaluation, edge

    # -- service surface --------------------------------------------------
    def create_trial(self, data, actor_id):
        if data.name in self.names:
            raise Problem(409, "trial_name_conflict", "试验名称已存在。")
        if data.rims:
            rims = [r.model_dump() for r in data.rims]
        else:
            raise Problem(404, "run_missing", "Approved run release is unavailable in this test.")
        design = trial.design_trial(rims, seed=data.seed)
        tid = str(uuid4())
        self.names[data.name] = tid
        self.trials[tid] = {
            "id": tid, "name": data.name, "state": "pending", "seed": data.seed,
            "mlow": data.missing_hours_low, "mhigh": data.missing_hours_high,
            "design": design, "report": None, "events": [],
            "entries": {}, "entries_list": [], "switches": [], "orders": {},
            "created_at": datetime.now(UTC).isoformat(),
        }
        return self._detail(self.trials[tid])

    def list_trials(self, limit, offset):
        rows = list(self.trials.values())[offset:offset + limit]
        return [{"id": t["id"], "name": t["name"], "state": t["state"], "seed": t["seed"],
                 "created_at": t["created_at"], "updated_at": t["created_at"]} for t in rows]

    def get_detail(self, trial_id):
        return self._detail(self._get(trial_id))

    def add_work_records(self, trial_id, data, actor_id):
        t = self._get(trial_id)
        known = {r["rim_id"] for r in t["design"]["assignment_rows"]}
        for item in data.records:
            if item.rim_id not in known:
                raise Problem(422, "rim_not_in_trial", f"车圈 {item.rim_id} 不在试验中。")
            t["entries"].setdefault(item.rim_id, []).append({"minutes": item.minutes, "kind": "return"})
            t["entries_list"].append({"rim_id": item.rim_id, "kind": "return", "minutes": item.minutes})
        gate, edge = self._recompute(t, "work_hours_returned", "work-records")
        return {"detail": self._detail(t), "gate": gate["gate"], "permission_edge": edge}

    def add_corrections(self, trial_id, data, actor_id):
        t = self._get(trial_id)
        known = {r["rim_id"] for r in t["design"]["assignment_rows"]}
        for item in data.corrections:
            if item.rim_id not in known:
                raise Problem(422, "rim_not_in_trial", f"车圈 {item.rim_id} 不在试验中。")
            previous = t["entries"].get(item.rim_id, [{}])[-1].get("minutes") if t["entries"].get(item.rim_id) else None
            t["entries"].setdefault(item.rim_id, []).append({"minutes": item.minutes, "kind": "correction"})
            t["entries_list"].append({"rim_id": item.rim_id, "kind": "correction",
                                      "minutes": item.minutes, "previous_minutes": previous,
                                      "note": item.note})
        gate, edge = self._recompute(t, "late_work_hours_correction", "corrections")
        return {"detail": self._detail(t), "gate": gate["gate"], "permission_edge": edge}

    def add_switches(self, trial_id, data, actor_id):
        t = self._get(trial_id)
        for item in data.switches:
            t["switches"].append({"rim_id": item.rim_id, "to_method": item.to_method,
                                  "at": (item.at or datetime.now(UTC)).isoformat(), "note": item.note or ""})
        gate, _ = self._recompute(t, "method_switch_recorded", "switches")
        return {"detail": self._detail(t), "gate": gate["gate"]}

    def issue_orders(self, trial_id, data, actor_id):
        t = self._get(trial_id)
        trial.ensure_issuable(t["events"], datetime.now(UTC))  # raises TrialRuleError -> 409 handler
        rows_by_rim = {r["rim_id"]: r for r in t["design"]["assignment_rows"]}
        code = t["id"].replace("-", "")[:8].upper()
        created = []
        for rim_id in data.rim_ids:
            row = rows_by_rim.get(rim_id)
            if row is None:
                raise Problem(422, "rim_not_in_trial", f"车圈 {rim_id} 不在试验中。")
            if row["assigned_method"] != trial.METHOD_NEW:
                raise Problem(422, "only_new_method_rims", "该轮抽签为旧法。")
            if rim_id in t["orders"]:
                created.append(t["orders"][rim_id])
                continue
            seq = len(t["orders"]) + 1
            no = trial.format_order_no(code, seq)
            order = trial.create_order(no, t["id"], row["pair_id"], rim_id,
                                        datetime.now(UTC), events=t["events"])
            t["orders"][rim_id] = order
            created.append(order)
        return {"orders": created, "detail": self._detail(t)}

    def claim_order(self, trial_id, order_no, actor_id):
        t = self._get(trial_id)
        order = next((o for o in t["orders"].values() if o["order_no"] == order_no), None)
        if order is None:
            raise Problem(404, "order_missing", f"新法单 {order_no} 不存在。")
        order.update(trial.claim_order(order, datetime.now(UTC)))
        return order

    def sync_starts(self, trial_id, data, actor_id):
        t = self._get(trial_id)
        decisions = []
        for report in data.starts:
            order = next((o for o in t["orders"].values() if o["order_no"] == report.order_no), None)
            if order is None:
                raise Problem(404, "order_missing", f"新法单 {report.order_no} 不存在。")
            started = trial.start_order(order, report.started_at, offline=report.offline)
            reconciled = trial.reconcile_order(started, t["events"],
                                               merged_at=data.merged_at or datetime.now(UTC))
            order.update(reconciled["order"])
            decisions.append(reconciled["decision"])
        review_ids = [d["order_no"] for d in decisions if d["outcome"] == trial.ORDER_REVIEW]
        confirmed = [d["order_no"] for d in decisions if d["outcome"] == trial.ORDER_CONFIRMED]
        return {"merge": {"merged_count": len(decisions), "confirmed_orders": confirmed,
                          "review_order_ids": review_ids, "results": decisions},
                "orders": list(t["orders"].values()), "detail": self._detail(t)}

    def resolve_review(self, trial_id, order_no, data, actor_id):
        t = self._get(trial_id)
        order = next((o for o in t["orders"].values() if o["order_no"] == order_no), None)
        if order is None:
            raise Problem(404, "order_missing", f"新法单 {order_no} 不存在。")
        order.update(trial.resolve_review(order, data.decision, data.note,
                                          reviewer_id=str(actor_id), at=datetime.now(UTC)))
        return order


@pytest.fixture
def api(monkeypatch):
    fake = FakeTrialService()
    for name in ("create_trial", "list_trials", "get_detail", "add_work_records",
                 "add_corrections", "add_switches", "issue_orders", "claim_order",
                 "sync_starts", "resolve_review"):
        monkeypatch.setattr(trial_service_module, name, getattr(fake, name))
    monkeypatch.setattr("src.routes.trials.write_allowed", lambda *a, **k: True)
    user = {"id": uuid4(), "username": "analyst", "role": "analyst", "active": True}
    app.dependency_overrides[current_user] = lambda: user
    client = TestClient(app)
    yield client, user, fake
    app.dependency_overrides.clear()


def _rims_payload():
    return {"rims": [
        {"rim_id": "r1", "bench_kind": "standard-stand", "estimate_minutes": 30.0},
        {"rim_id": "r2", "bench_kind": "standard-stand", "estimate_minutes": 34.0},
        {"rim_id": "r3", "bench_kind": "standard-stand", "estimate_minutes": 40.0},
        {"rim_id": "r4", "bench_kind": "standard-stand", "estimate_minutes": 46.0},
    ], "seed": 20261202}


def test_workflow_doc_lists_trial_rules(api):
    client, _, _ = api
    resp = client.get("/api/workflow")
    assert resp.status_code == 200
    assert resp.json()["trial"]["gate"].startswith("整批平均省时下界")


def test_trial_requires_authentication():
    client = TestClient(app)
    resp = client.get("/api/trials")
    assert resp.status_code == 401
    assert resp.json()["code"] == "unauthenticated"


def test_create_trial_validation_and_list(api):
    client, user, fake = api
    # 缺少 name / rims 且无 run_id -> 422
    resp = client.post("/api/trials", json={"seed": 1})
    assert resp.status_code == 422
    # 正常创建
    resp = client.post("/api/trials", json={"name": "W6-pilot-01", **_rims_payload()})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["state"] == "pending"
    assert body["design"]["pair_count"] == 2
    assert len(body["design"]["assignment_rows"]) == 4
    # 重名 -> 409
    dup = client.post("/api/trials", json={"name": "W6-pilot-01", **_rims_payload()})
    assert dup.status_code == 409 and dup.json()["code"] == "trial_name_conflict"
    # 列表
    listed = client.get("/api/trials")
    assert listed.status_code == 200 and listed.json()[0]["name"] == "W6-pilot-01"
    # 详情 404
    assert client.get(f"/api/trials/{uuid4()}").status_code == 404


def test_reader_cannot_create(api):
    client, user, _ = api
    user["role"] = "reader"
    resp = client.post("/api/trials", json={"name": "should-fail", **_rims_payload()})
    assert resp.status_code == 403
    assert resp.json()["code"] == "forbidden"


def test_full_governance_flow_over_http(api):
    client, user, fake = api
    created = client.post("/api/trials", json={"name": "W6-flow", **_rims_payload()})
    tid = created.json()["id"]
    rows = created.json()["design"]["assignment_rows"]
    new_rims = [r["rim_id"] for r in rows if r["assigned_method"] == "new"]
    old_rims = [r["rim_id"] for r in rows if r["assigned_method"] == "old"]
    assert len(new_rims) == 2 and len(old_rims) == 2

    # 工时回传：抽签分组下每对 old=30 / new=20 -> 平均省时下界 +10 -> 放行
    records = [{"rim_id": rid, "minutes": 20.0} for rid in new_rims]
    records += [{"rim_id": rid, "minutes": 30.0} for rid in old_rims]
    resp = client.post(f"/api/trials/{tid}/work-records", json={"records": records})
    assert resp.status_code == 200, resp.text
    gate = resp.json()["gate"]
    assert gate["released"] is True and gate["lower_bound_minutes"] == 10.0
    grant_at = resp.json()["detail"]["permission"]["last_event"]["at"]

    # 非法轮号 -> 422
    bad = client.post(f"/api/trials/{tid}/work-records",
                      json={"records": [{"rim_id": "ghost", "minutes": 10}]})
    assert bad.status_code == 422 and bad.json()["code"] == "rim_not_in_trial"

    # 开新法单并领取
    issued = client.post(f"/api/trials/{tid}/orders", json={"rim_ids": new_rims})
    assert issued.status_code == 200, issued.text
    orders = issued.json()["orders"]
    assert len(orders) == 2 and all(o["status"] == "issued" for o in orders)
    order_a, order_b = orders[0]["order_no"], orders[1]["order_no"]
    assert client.post(f"/api/trials/{tid}/orders/{order_a}/claim").status_code == 200
    assert client.post(f"/api/trials/{tid}/orders/{order_b}/claim").status_code == 200

    # 中途换法照实记（不影响 ITT 放行结论）
    sw = client.post(f"/api/trials/{tid}/switches",
                     json={"switches": [{"rim_id": new_rims[0], "to_method": "old",
                                        "note": "现场夹具异常，临时换回常规做法"}]})
    assert sw.status_code == 200 and sw.json()["gate"]["released"] is True

    # 晚到更正：一枚新法轮 20 -> 200，整批下界转负 -> 停发
    corr = client.post(f"/api/trials/{tid}/corrections", json={"corrections": [
        {"rim_id": new_rims[0], "minutes": 200.0, "note": "晚到的加班工时更正，深圈卡帽超时"}]})
    assert corr.status_code == 200, corr.text
    body = corr.json()
    assert body["gate"]["released"] is False
    assert body["permission_edge"]["type"] == "revoke"
    revoke_at = body["detail"]["permission"]["last_event"]["at"]

    # 停发后再开单 -> 409 issuance_stopped（即使轮次已有单也先过闸门）
    stopped = client.post(f"/api/trials/{tid}/orders", json={"rim_ids": [new_rims[1]]})
    assert stopped.status_code == 409 and stopped.json()["code"] == "issuance_stopped"

    # 断网合并：A 的开工时点取 grant 与 revoke 之间 -> 确认；B 在停发后 -> 复核
    grant_dt = datetime.fromisoformat(grant_at)
    revoke_dt = datetime.fromisoformat(revoke_at)
    started_before = (grant_dt + (revoke_dt - grant_dt) / 2).isoformat()
    started_after = (revoke_dt + timedelta(seconds=30)).isoformat()
    sync = client.post(f"/api/trials/{tid}/sync", json={"starts": [
        {"order_no": order_a, "started_at": started_before, "offline": True},
        {"order_no": order_b, "started_at": started_after, "offline": True},
    ]})
    assert sync.status_code == 200, sync.text
    merge = sync.json()["merge"]
    assert merge["confirmed_orders"] == [order_a]
    assert merge["review_order_ids"] == [order_b]

    # 复核队列可见；analyst 无权处置 -> 403；reviewer 处置 -> 200
    items = client.get(f"/api/trials/{tid}/review-items")
    assert items.status_code == 200 and [i["order_no"] for i in items.json()["items"]] == [order_b]
    resolve_forbidden = client.post(
        f"/api/trials/{tid}/review-items/{order_b}/resolve",
        json={"decision": "void_order", "note": "开工时停发令已生效，作废该单"})
    assert resolve_forbidden.status_code == 403
    user["role"] = "reviewer"
    resolved = client.post(
        f"/api/trials/{tid}/review-items/{order_b}/resolve",
        json={"decision": "void_order", "note": "开工时停发令已生效，作废该单"})
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "voided"

    # 说明过短 -> 422（换一张待复核单再验；这里直接验证 schema 层）
    short = client.post(
        f"/api/trials/{tid}/review-items/{order_b}/resolve",
        json={"decision": "confirm_original", "note": "短"})
    assert short.status_code == 422


def test_sync_rejects_unknown_order(api):
    client, _, _ = api
    created = client.post("/api/trials", json={"name": "W6-sync-404", **_rims_payload()})
    tid = created.json()["id"]
    resp = client.post(f"/api/trials/{tid}/sync", json={"starts": [
        {"order_no": "NWO-NOPE-9999", "started_at": datetime.now(UTC).isoformat()}]})
    assert resp.status_code == 404 and resp.json()["code"] == "order_missing"
