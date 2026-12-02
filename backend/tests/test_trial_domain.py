"""Rule-level tests for the paired spoke-cap trial (no database required)."""

from datetime import datetime, timedelta, timezone

import pytest

from src.domain import trial

UTC = timezone.utc
T0 = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
GRANT_AT = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
REVOKE_AT = datetime(2026, 12, 2, 15, 10, tzinfo=UTC)


def rims_spec():
    """Four standard + two deep rims with known estimates."""
    return [
        {"rim_id": "s1", "bench_kind": "standard-stand", "estimate_minutes": 30.0},
        {"rim_id": "s2", "bench_kind": "standard-stand", "estimate_minutes": 34.0},
        {"rim_id": "s3", "bench_kind": "standard-stand", "estimate_minutes": 40.0},
        {"rim_id": "s4", "bench_kind": "standard-stand", "estimate_minutes": 46.0},
        {"rim_id": "d1", "bench_kind": "deep-rim-stand", "estimate_minutes": 28.0},
        {"rim_id": "d2", "bench_kind": "deep-rim-stand", "estimate_minutes": 33.0},
    ]


def design(seed=20261202):
    return trial.design_trial(rims_spec(), seed=seed)


# --- 配对 -------------------------------------------------------------------

def test_pairing_groups_by_bench_kind_and_pairs_adjacent():
    result = trial.pair_rims(rims_spec())
    assert result["pair_count"] == 3
    standard_pairs = [p for p in result["pairs"] if p["bench_kind"] == "standard-stand"]
    deep_pairs = [p for p in result["pairs"] if p["bench_kind"] == "deep-rim-stand"]
    # 同类内按估时排序后相邻配对：(s1,s2) 与 (s3,s4)
    assert [[m["rim_id"] for m in p["members"]] for p in standard_pairs] == [["s1", "s2"], ["s3", "s4"]]
    assert standard_pairs[0]["estimate_gap_minutes"] == 4.0
    assert [[m["rim_id"] for m in p["members"]] for p in deep_pairs] == [["d1", "d2"]]
    assert result["unpaired"] == []


def test_pairing_odd_count_leaves_last_estimate_unpaired():
    rims = rims_spec() + [{"rim_id": "s5", "bench_kind": "standard-stand", "estimate_minutes": 99.0}]
    result = trial.pair_rims(rims)
    assert result["pair_count"] == 3  # standard now 5 -> 2 pairs + 1 leftover
    assert result["unpaired"] == [{
        "rim_id": "s5", "bench_kind": "standard-stand",
        "estimate_minutes": 99.0, "reason": "odd_count_within_bench_kind",
        "out_of_range": False,
    }]


def test_pairing_tie_break_is_deterministic_by_id():
    rims = [
        {"rim_id": "b", "bench_kind": "k", "estimate_minutes": 10.0},
        {"rim_id": "a", "bench_kind": "k", "estimate_minutes": 10.0},
        {"rim_id": "d", "bench_kind": "k", "estimate_minutes": 20.0},
        {"rim_id": "c", "bench_kind": "k", "estimate_minutes": 20.0},
    ]
    result = trial.pair_rims(rims)
    assert [m["rim_id"] for m in result["pairs"][0]["members"]] == ["a", "b"]
    assert [m["rim_id"] for m in result["pairs"][1]["members"]] == ["c", "d"]


def test_pairing_rejects_bad_inputs():
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.pair_rims([])
    assert ei.value.code == "no_rims"
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.pair_rims([{"rim_id": "a", "bench_kind": "k", "estimate_minutes": 1},
                         {"rim_id": "a", "bench_kind": "k", "estimate_minutes": 2}])
    assert ei.value.code == "duplicate_rim"
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.pair_rims([{"rim_id": "a", "bench_kind": "", "estimate_minutes": 1},
                         {"rim_id": "b", "bench_kind": "k", "estimate_minutes": 2}])
    assert ei.value.code == "invalid_bench_kind"
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.pair_rims([{"rim_id": "a", "bench_kind": "k", "estimate_minutes": -1},
                         {"rim_id": "b", "bench_kind": "k", "estimate_minutes": 2}])
    assert ei.value.code == "invalid_minutes"


def test_pairing_needs_two_rims_per_kind():
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.pair_rims([{"rim_id": "a", "bench_kind": "k", "estimate_minutes": 1}])
    assert ei.value.code == "no_pairs"


# --- 抽签 -------------------------------------------------------------------

def test_lottery_assigns_one_new_and_one_old_per_pair_and_is_reproducible():
    d1 = design(seed=42)
    d2 = design(seed=42)
    assert d1["assignment_rows"] == d2["assignment_rows"]
    rows = d1["assignment_rows"]
    assert len(rows) == 6
    for pair in d1["lottery"]["assignments"]:
        pair_rows = [r for r in rows if r["pair_id"] == pair["pair_id"]]
        methods = sorted(r["assigned_method"] for r in pair_rows)
        assert methods == ["new", "old"]
        assert pair["new_rim_id"] in {r["rim_id"] for r in pair_rows}
        assert pair["draw"]["seed"] == 42
        assert pair["draw"]["coin"] in (0, 1)
        assert pair["draw"]["new_side"] in ("left", "right")
    # 每个车圈恰好出现一次
    assert {r["rim_id"] for r in rows} == {r["rim_id"] for r in rims_spec()}


def test_lottery_first_coin_matches_raw_rng_sequence():
    import random
    d = design(seed=7)
    expected_coin = random.Random(7).randrange(2)
    assert d["lottery"]["assignments"][0]["draw"]["coin"] == expected_coin


def test_different_seeds_can_change_assignment_but_keep_balance():
    d_a = design(seed=1)
    d_b = design(seed=2)
    # 结构不变量对任意种子成立
    for d in (d_a, d_b):
        for pair in d["lottery"]["assignments"]:
            assert pair["new_rim_id"] != pair["old_rim_id"]


# --- 区间与门槛 -------------------------------------------------------------

def test_pair_interval_known_known_is_exact():
    iv = trial.pair_saving_interval(new_minutes=30.0, old_minutes=40.0)
    assert iv["lower_minutes"] == 10.0
    assert iv["upper_minutes"] == 10.0
    assert iv["point_minutes"] == 10.0
    assert iv["new_missing"] is False and iv["old_missing"] is False


def test_pair_interval_missing_bounds_propagate_conservatively():
    # 新法工时未回：t_new ∈ [0,180]，d = t_old - t_new ∈ [40-180, 40-0]
    iv_new_missing = trial.pair_saving_interval(None, 40.0)
    assert (iv_new_missing["lower_minutes"], iv_new_missing["upper_minutes"]) == (-140.0, 40.0)
    # 旧法工时未回：d = t_old - 30 ∈ [0-30, 180-30]
    iv_old_missing = trial.pair_saving_interval(30.0, None)
    assert (iv_old_missing["lower_minutes"], iv_old_missing["upper_minutes"]) == (-30.0, 150.0)
    # 两轮都未回
    iv_both = trial.pair_saving_interval(None, None)
    assert (iv_both["lower_minutes"], iv_both["upper_minutes"]) == (-180.0, 180.0)


def test_gate_requires_strictly_positive_lower_bound():
    d = design(seed=1)
    rows = d["assignment_rows"]
    # 构造三对省时 +10 / -10 / 0 -> 均值下界恰为 0
    mins = {}
    by_pair = {}
    for r in rows:
        by_pair.setdefault(r["pair_id"], {})[r["assigned_method"]] = r["rim_id"]
    effects = {"P001": 10.0, "P002": -10.0, "P003": 0.0}
    for pid, effect in effects.items():
        slot = by_pair[pid]
        mins[slot["old"]] = 40.0
        mins[slot["new"]] = 40.0 - effect  # d = old - new = effect
    report = trial.evaluate_itt(rows, mins)
    assert report["lower_bound_minutes"] == 0.0
    assert report["gate"]["released"] is False

    # 整体平移 +1 分钟：均值下界 = 1 > 0 才放行
    mins_pos = {rid: m for rid, m in mins.items()}
    for pid, slot in by_pair.items():
        mins_pos[slot["new"]] -= 1.0
    report_pos = trial.evaluate_itt(rows, mins_pos)
    assert report_pos["lower_bound_minutes"] == 1.0
    assert report_pos["gate"]["released"] is True


def test_missing_hours_widen_batch_range_and_block_gate():
    d = design(seed=2)
    rows = d["assignment_rows"]
    mins = {r["rim_id"]: 30.0 + (5 if r["assigned_method"] == "old" else 0) for r in rows}
    full = trial.evaluate_itt(rows, mins)
    assert full["gate"]["released"] is True
    # 让 P001 的新法轮工时未回
    first_new = next(r["rim_id"] for r in rows if r["pair_id"] == "P001" and r["assigned_method"] == "new")
    partial = trial.evaluate_itt(rows, {k: v for k, v in mins.items() if k != first_new})
    assert first_new in partial["missing_rim_ids"]
    assert partial["lower_bound_minutes"] < full["lower_bound_minutes"]
    assert partial["gate"]["released"] is False


def test_missing_range_validation():
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.missing_bounds(3, 0)
    assert ei.value.code == "bad_missing_range"


def test_itt_groups_by_lottery_even_after_switch():
    d = design(seed=3)
    rows = d["assignment_rows"]
    new_rims = [r["rim_id"] for r in rows if r["assigned_method"] == "new"]
    old_rims = [r["rim_id"] for r in rows if r["assigned_method"] == "old"]
    mins = {rid: 20.0 for rid in old_rims}
    mins.update({rid: 12.0 for rid in new_rims})  # 抽签口径每对省 8 分钟
    # 第一枚新法轮中途换用旧法（照实记）
    switched_rim = new_rims[0]
    switches = [{"rim_id": switched_rim, "to_method": "old", "at": T0.isoformat(), "note": "夹具问题"}]
    result = trial.evaluate_trial(d, mins, switches)
    itt = result["itt"]
    # ITT 门槛仍按抽签：每对 d=8 -> 下界 8，放行
    assert itt["lower_bound_minutes"] == pytest.approx(8.0, abs=1e-6)
    assert itt["gate"]["released"] is True
    # 换法记录可查
    assert result["switches"][0]["rim_id"] == switched_rim
    assert result["switches"][0]["actual_method"] == "old"
    # per-protocol 参考口径把该轮计入旧法组
    pp = result["per_protocol"]
    assert switched_rim in pp["old_group"]["rim_ids"]
    assert pp["gate_uses"] == "itt_by_lottery_assignment"


def test_switch_to_unknown_rim_rejected():
    d = design()
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.apply_switch_log(d["assignment_rows"], [{"rim_id": "ghost", "to_method": "old"}])
    assert ei.value.code == "switch_unknown_rim"


# --- 许可时间线 -------------------------------------------------------------

def test_permission_edge_only_on_flip():
    assert trial.permission_edge(False, True, GRANT_AT, "pass")["type"] == "grant"
    assert trial.permission_edge(True, True, GRANT_AT, "pass") is None
    edge = trial.permission_edge(True, False, REVOKE_AT, "correction")
    assert edge["type"] == "revoke" and edge["at"].startswith("2026-12-02T15:10")


def test_timeline_build_collapses_and_sorts():
    evals = [
        {"at": GRANT_AT - timedelta(hours=2), "released": False, "reason": "partial"},
        {"at": GRANT_AT - timedelta(hours=1), "released": False},
        {"at": GRANT_AT, "released": True, "reason": "all returned"},
        {"at": GRANT_AT + timedelta(minutes=5), "released": True},  # 未翻转
    ]
    events = trial.build_permission_timeline(evals)
    assert [e["type"] for e in events] == ["grant"]
    assert events[0]["at"].startswith("2026-12-02T14:00")

    # 随后的更正评估导致翻转 -> 追加 revoke
    evals.append({"at": REVOKE_AT, "released": False, "reason": "correction"})
    events2 = trial.build_permission_timeline(evals)
    assert [e["type"] for e in events2] == ["grant", "revoke"]


def test_permission_active_at_replays_events_with_boundary():
    events = [
        {"type": "grant", "at": GRANT_AT.isoformat()},
        {"type": "revoke", "at": REVOKE_AT.isoformat()},
    ]
    assert trial.permission_active_at(events, GRANT_AT - timedelta(seconds=1)) is False
    assert trial.permission_active_at(events, GRANT_AT) is True       #  grant 时点生效
    assert trial.permission_active_at(events, REVOKE_AT - timedelta(seconds=1)) is True
    assert trial.permission_active_at(events, REVOKE_AT) is False     #  停发时点即停
    assert trial.permission_active_at(events, REVOKE_AT + timedelta(minutes=1)) is False


def test_ensure_issuable_guard():
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.ensure_issuable([], T0)
    assert ei.value.code == "issuance_stopped"
    events = [{"type": "grant", "at": GRANT_AT.isoformat()}]
    trial.ensure_issuable(events, GRANT_AT + timedelta(minutes=10))  # 不抛


# --- 新法单与离线合并 -------------------------------------------------------

def _granted_events():
    return [{"type": "grant", "at": GRANT_AT.isoformat(), "reason": "gate passed"}]


def test_order_lifecycle_and_reconcile_before_stop_confirmed():
    events = _granted_events()
    order = trial.create_order("NWO-ABC12345-0001", "t1", "P001", "s1", GRANT_AT + timedelta(minutes=5),
                               events=events)
    assert order["status"] == "issued"
    order = trial.claim_order(order, GRANT_AT + timedelta(minutes=10))
    assert order["status"] == "claimed"
    started = GRANT_AT + timedelta(minutes=40)  # 14:40，早于 15:10 停发
    order = trial.start_order(order, started, offline=True)
    assert order["status"] == "started" and order["offline"] is True
    result = trial.reconcile_order(order, events, merged_at=REVOKE_AT + timedelta(minutes=50))
    assert result["decision"]["outcome"] == trial.ORDER_CONFIRMED
    assert result["order"]["status"] == trial.ORDER_CONFIRMED


def test_start_after_revoke_routes_to_review():
    events = _granted_events() + [{"type": "revoke", "at": REVOKE_AT.isoformat()}]
    order = trial.create_order("NWO-X-0002", "t1", "P002", "s3", GRANT_AT + timedelta(minutes=6),
                               events=events)
    order = trial.claim_order(order, GRANT_AT + timedelta(minutes=12))
    order = trial.start_order(order, REVOKE_AT + timedelta(minutes=10))  # 15:20
    result = trial.reconcile_order(order, events)
    assert result["decision"]["outcome"] == trial.ORDER_REVIEW
    assert result["order"]["status"] == trial.ORDER_REVIEW


def test_start_at_revoke_boundary_goes_to_review():
    events = _granted_events() + [{"type": "revoke", "at": REVOKE_AT.isoformat()}]
    order = trial.create_order("NWO-X-0003", "t1", "P003", "d1", GRANT_AT + timedelta(minutes=7),
                               events=events)
    order = trial.claim_order(order, GRANT_AT + timedelta(minutes=13))
    order = trial.start_order(order, REVOKE_AT)  # 恰在停发时点
    result = trial.reconcile_order(order, events)
    assert result["decision"]["outcome"] == trial.ORDER_REVIEW
    assert result["decision"]["permission_active_at_start"] is False


def test_cannot_issue_before_grant_or_start_unclaimed():
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.create_order("NWO-X-0004", "t1", "P001", "s1", T0)  # 无事件
    assert ei.value.code == "issuance_stopped"
    events = _granted_events()
    order = trial.create_order("NWO-X-0005", "t1", "P001", "s1", GRANT_AT, events=events)
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.start_order(order, GRANT_AT + timedelta(minutes=5))  # 未领取
    assert ei.value.code == "order_not_claimed"
    claimed = trial.claim_order(order, GRANT_AT)
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.claim_order(claimed, GRANT_AT + timedelta(minutes=1))
    assert ei.value.code == "order_not_issuable"


def test_duplicate_start_same_timestamp_is_idempotent():
    events = _granted_events()
    order = trial.create_order("NWO-X-0006", "t1", "P001", "s1", GRANT_AT, events=events)
    order = trial.claim_order(order, GRANT_AT)
    started = trial.start_order(order, GRANT_AT + timedelta(minutes=20))
    replay = trial.start_order(started, GRANT_AT + timedelta(minutes=20))
    assert replay.get("duplicate") is True
    assert replay["status"] == trial.ORDER_STARTED


def test_reconcile_starts_batch_splits_confirm_and_review():
    events = _granted_events() + [{"type": "revoke", "at": REVOKE_AT.isoformat()}]
    specs = [
        ("NWO-B-0001", "s1", GRANT_AT + timedelta(minutes=20), trial.ORDER_CONFIRMED),
        ("NWO-B-0002", "s3", REVOKE_AT + timedelta(minutes=5), trial.ORDER_REVIEW),
        ("NWO-B-0003", "d1", REVOKE_AT - timedelta(minutes=2), trial.ORDER_CONFIRMED),
    ]
    orders = []
    for no, rim, start, _outcome in specs:
        o = trial.create_order(no, "t1", "P001", rim, GRANT_AT + timedelta(minutes=2), events=events)
        o = trial.claim_order(o, GRANT_AT + timedelta(minutes=3))
        o = trial.start_order(o, start)
        orders.append(o)
    batch = trial.reconcile_starts(orders, events, merged_at=REVOKE_AT + timedelta(hours=1))
    assert batch["confirmed_orders"] == ["NWO-B-0001", "NWO-B-0003"]
    assert batch["review_order_ids"] == ["NWO-B-0002"]
    assert batch["merged_count"] == 3


def test_resolve_review_decisions_and_note_validation():
    events = _granted_events() + [{"type": "revoke", "at": REVOKE_AT.isoformat()}]
    order = trial.create_order("NWO-R-0001", "t1", "P002", "s3", GRANT_AT, events=events)
    order = trial.claim_order(order, GRANT_AT)
    order = trial.start_order(order, REVOKE_AT + timedelta(minutes=8))
    reviewed = trial.reconcile_order(order, events)["order"]
    assert reviewed["status"] == trial.ORDER_REVIEW
    # 说明过短拒绝
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.resolve_review(reviewed, trial.VOID_ORDER, "太短", reviewer_id="rev-1")
    assert ei.value.code == "bad_review_note"
    voided = trial.resolve_review(
        reviewed, trial.VOID_ORDER, "开工晚于停发时点，原单不能覆盖", reviewer_id="rev-1", at=T0,
    )
    assert voided["status"] == trial.ORDER_VOIDED
    assert voided["review_decision"] == "void_order" and voided["reviewed_by"] == "rev-1"
    # 已处置的单不能重复复核
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.resolve_review(voided, trial.RECONFIRM_ORIGINAL, "再次复核说明文字足够长", reviewer_id="rev-1")
    assert ei.value.code == "review_not_open"


def test_full_prompt_scenario_gate_grant_correction_revoke_and_merge():
    """贯穿题目全部规则的端到端纯函数情景。"""
    d = design(seed=20261202)
    rows = d["assignment_rows"]
    pair_slots = {}
    for r in rows:
        pair_slots.setdefault(r["pair_id"], {})[r["assigned_method"]] = r["rim_id"]

    # 1) 首轮工时：3 枚未回 -> 保守下界为负，不放行
    full_times = {}
    for pid, slot in pair_slots.items():
        full_times[slot["old"]] = 42.0
        full_times[slot["new"]] = 33.0  # 每对省 9 分钟
    missing = [pair_slots["P001"]["new"], pair_slots["P002"]["old"], pair_slots["P003"]["new"]]
    first = trial.evaluate_itt(rows, {k: v for k, v in full_times.items() if k not in missing})
    assert first["gate"]["released"] is False
    events = trial.build_permission_timeline([
        {"at": T0 + timedelta(hours=2), "released": first["gate"]["released"], "reason": "partial returns"},
    ])
    assert events == []
    with pytest.raises(trial.TrialRuleError):
        trial.ensure_issuable(events, T0 + timedelta(hours=2, minutes=5))

    # 2) 缺轮工时补齐 -> 全批 ITT 下界 +9 -> 放行（grant @14:00）
    second = trial.evaluate_itt(rows, full_times)
    assert second["gate"]["lower_bound_minutes"] == 9.0
    assert second["gate"]["released"] is True
    events = trial.build_permission_timeline([
        {"at": T0 + timedelta(hours=2), "released": False},
        {"at": GRANT_AT, "released": True, "reason": "all hours returned"},
    ])
    assert [e["type"] for e in events] == ["grant"]

    # 3) 中途换法照实记（不改变 ITT）
    switch_rim = pair_slots["P001"]["new"]
    ev = trial.evaluate_trial(
        d, full_times,
        [{"rim_id": switch_rim, "to_method": "old", "at": T0 + timedelta(hours=3),
          "note": "深圈夹具临时切换，记录实际做法"}],
    )
    assert ev["itt"]["gate"]["released"] is True
    assert ev["switches"][0]["actual_method"] == "old"

    # 4) 晚到更正：一枚新法轮工时 33 -> 160，整批省时下界转负 -> 停发
    corrected = dict(full_times)
    corrected[pair_slots["P001"]["new"]] = 160.0
    third = trial.evaluate_itt(rows, corrected)
    assert third["gate"]["released"] is False
    assert third["gate"]["lower_bound_minutes"] < 0
    timeline = trial.build_permission_timeline([
        {"at": GRANT_AT, "released": True},
        {"at": REVOKE_AT, "released": False, "reason": "late correction ledgered", "ref": "corr-7"},
    ])
    assert [e["type"] for e in timeline] == ["grant", "revoke"]
    with pytest.raises(trial.TrialRuleError) as ei:
        trial.create_order("NWO-FINAL-0009", "trial-1", "P001", pair_slots["P002"]["new"],
                           REVOKE_AT + timedelta(minutes=2), events=timeline)
    assert ei.value.code == "issuance_stopped"

    # 5) 断网已领单开工，合并按开工时点回读
    def make_order(no, pid, rim, issued, claimed, started):
        o = trial.create_order(no, "trial-1", pid, rim, issued, events=timeline)
        o = trial.claim_order(o, claimed)
        return trial.start_order(o, started, offline=True)

    o_ok = make_order("NWO-FINAL-0001", "P002", pair_slots["P002"]["new"],
                      GRANT_AT + timedelta(minutes=5), GRANT_AT + timedelta(minutes=10),
                      REVOKE_AT - timedelta(minutes=10))   # 15:00 开工 -> 确认
    o_bad = make_order("NWO-FINAL-0002", "P003", pair_slots["P003"]["new"],
                       GRANT_AT + timedelta(minutes=6), GRANT_AT + timedelta(minutes=11),
                       REVOKE_AT + timedelta(minutes=15))  # 15:25 开工 -> 复核
    batch = trial.reconcile_starts([o_ok, o_bad], timeline, merged_at=REVOKE_AT + timedelta(hours=2))
    assert batch["confirmed_orders"] == ["NWO-FINAL-0001"]
    assert batch["review_order_ids"] == ["NWO-FINAL-0002"]

    # 6) 复核处置
    bad_order = [o for o in batch["orders"] if o["order_no"] == "NWO-FINAL-0002"][0]
    final_order = trial.resolve_review(
        bad_order, trial.VOID_ORDER, "开工时停发令已生效，原单不予确认",
        reviewer_id="reviewer-uuid", at=REVOKE_AT + timedelta(hours=3),
    )
    assert final_order["status"] == trial.ORDER_VOIDED

