"""端到端演练：先松调辐帽配对试验的完整规则链路。

数据来源：``suowan-wheel-bench-W6.csv`` 的固定合成观测（与 seed_demo 同一
fixture），经 ``algorithm.evaluate`` 得到已审批口径的获批估时
（predicted_bench_minutes）。配对/抽签/门槛/许可时间线/断网对账全部调用
``src.domain.trial`` 的纯函数，时间线为脚本内固定的 2026-12-02 班次。

运行：
    cd backend && python -m scripts.trial_demo
或：
    python scripts/trial_demo.py

产物写入仓库根目录 ``trial-output/``：trial-report.json 与 trial-report.md。
本脚本不连接数据库、不启动服务；它是规则的可复算演示与交接样例。
"""

from __future__ import annotations

import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 允许直接 `python scripts/trial_demo.py` 运行：把 backend/ 加入 sys.path。
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.domain import algorithm, trial  # noqa: E402
from src.domain.contract import Parameters  # noqa: E402
from src.domain.fixture import sample_rows  # noqa: E402

UTC = timezone.utc
SEED = 20261202
OUTPUT_DIR = Path(os.environ.get(
    "TRIAL_DEMO_OUTPUT",
    str(BACKEND_DIR.parent / "trial-output"),
)).expanduser()

T_DESIGN = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
T_PARTIAL = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)
T_RETURNED = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
T_CORRECTION = datetime(2026, 12, 2, 15, 10, tzinfo=UTC)
T_MERGE = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)


def dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 2, hour, minute, tzinfo=UTC)


def build_approved_rims() -> list[dict]:
    """复用 W6 演示批次的 Theil–Sen 结果作为“获批估时”来源。"""
    result = algorithm.evaluate(sample_rows(), Parameters())
    return [
        {
            "rim_id": row["id"],
            "bench_kind": row["bench_kind"],
            "estimate_minutes": row["predicted_bench_minutes"],
            "out_of_range": bool(row.get("review")),
        }
        for row in result["records"]
    ]


def build_ledger(design: dict) -> dict[str, float]:
    """按固定种子构造演练工时：新法平均省约 8 分钟，带小幅确定性噪声。"""
    rng = random.Random(SEED + 1)
    minutes: dict[str, float] = {}
    for row in design["assignment_rows"]:
        base = float(row["estimate_minutes"])
        noise = rng.gauss(0.0, 2.2)
        if row["assigned_method"] == trial.METHOD_NEW:
            minutes[row["rim_id"]] = round(max(1.0, base - 8.0 + noise), 2)
        else:
            minutes[row["rim_id"]] = round(max(1.0, base + noise), 2)
    return minutes


def main() -> int:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    rims = build_approved_rims()
    design = trial.design_trial(rims, seed=SEED)
    assignments = {a["pair_id"]: a for a in design["lottery"]["assignments"]}

    ledger = build_ledger(design)

    # --- 阶段一：3 枚工时未回，按 [0,180] 分钟求区间 -> 下界为负，不放行 ----
    missing_ids = [
        assignments["P001"]["new_rim_id"],
        assignments["P002"]["old_rim_id"],
        assignments["P003"]["new_rim_id"],
    ]
    partial_minutes = {rid: m for rid, m in ledger.items() if rid not in missing_ids}
    stage1 = trial.evaluate_itt(design["assignment_rows"], partial_minutes)
    timeline_stage1 = trial.build_permission_timeline([
        {"at": T_PARTIAL, "released": stage1["gate"]["released"], "reason": "partial hours returned"}
    ])
    issue_before_grant = None
    try:
        trial.ensure_issuable(timeline_stage1, T_PARTIAL + timedelta(minutes=5))
    except trial.TrialRuleError as exc:
        issue_before_grant = {"code": exc.code, "message": exc.message}

    # --- 阶段二：缺轮工时补齐，全批 ITT 下界为正 -> 放行（grant 14:00） ------
    stage2 = trial.evaluate_itt(design["assignment_rows"], ledger)
    timeline = trial.build_permission_timeline([
        {"at": T_PARTIAL, "released": False, "reason": "partial hours returned"},
        {"at": T_RETURNED, "released": stage2["gate"]["released"], "reason": "all hours returned"},
    ])
    assert stage2["gate"]["released"], "演练情景要求补齐后下界为正"

    # --- 中途换法照实记录（2 起），ITT 门槛不变 -----------------------------
    switch_events = [
        {
            "rim_id": assignments["P002"]["new_rim_id"],
            "to_method": trial.METHOD_OLD,
            "at": dt(11, 20),
            "note": "该轮调辐帽曾夹死，现场中途换回常规顺序，照实记录",
        },
        {
            "rim_id": assignments["P005"]["old_rim_id"],
            "to_method": trial.METHOD_NEW,
            "at": dt(11, 40),
            "note": "旧法分组轮次尝试先松帽，记为中途换法",
        },
    ]
    with_switches = trial.evaluate_trial(design, ledger, switch_events)

    # --- 阶段三：晚到更正入账，把下界压到非正 -> revoke（停发 15:10） --------
    correction_rim = assignments["P007"]["new_rim_id"]  # P001–P007 均为深圈台架
    target_time = ledger[correction_rim]
    # 精确计算越过门槛所需的更正后工时，并加 30 分钟余量，构造一条可信的加班更正。
    crossing = target_time + stage2["total_lower_minutes"] + 30.0
    corrected_ledger = dict(ledger)
    corrected_ledger[correction_rim] = round(crossing, 2)
    stage3 = trial.evaluate_itt(design["assignment_rows"], corrected_ledger)
    timeline = trial.build_permission_timeline([
        {"at": T_PARTIAL, "released": False},
        {"at": T_RETURNED, "released": True, "reason": "all hours returned"},
        {"at": T_CORRECTION, "released": stage3["gate"]["released"],
         "reason": "late work-hours correction ledgered", "ref": f"corr-{correction_rim}"},
    ])
    assert not stage3["gate"]["released"], "更正后下界应不再为正"
    revoke_event = timeline[-1]

    # 停发后尝试新开一张新法单 -> 被闸门拒绝
    issue_after_revoke = None
    try:
        trial.create_order(
            "NWO-W6-DEMO-0007", "w6-paired-pilot", "P008",
            assignments["P008"]["new_rim_id"], dt(15, 12), events=timeline,
        )
    except trial.TrialRuleError as exc:
        issue_after_revoke = {"order_no": "NWO-W6-DEMO-0007", "code": exc.code, "message": exc.message,
                              "at": trial.iso(dt(15, 12))}

    # --- 断网已领新法单：6 张单的开工/合并/回读 -----------------------------
    order_specs = [
        # seq, pair, issued, claimed, started
        (1, "P001", dt(14, 5), dt(14, 10), dt(15, 0)),
        (2, "P002", dt(14, 6), dt(14, 11), dt(15, 20)),
        (3, "P003", dt(14, 7), dt(14, 12), dt(15, 9)),
        (4, "P004", dt(14, 8), dt(14, 13), T_CORRECTION),   # 恰为停发时点 -> 复核
        (5, "P005", dt(14, 9), dt(14, 14), dt(15, 25)),
        (6, "P006", dt(14, 10), dt(14, 15), dt(15, 5)),
    ]
    orders = []
    for seq, pair_id, issued_at, claimed_at, started_at in order_specs:
        rim_id = assignments[pair_id]["new_rim_id"]
        order_no = f"NWO-W6-DEMO-{seq:04d}"
        order = trial.create_order(
            order_no, "w6-paired-pilot", pair_id, rim_id, issued_at,
            created_by="analyst-demo", events=timeline,
        )
        order = trial.claim_order(order, claimed_at)
        order = trial.start_order(order, started_at, offline=True)
        orders.append(order)

    merge = trial.reconcile_starts(orders, timeline, merged_at=T_MERGE)

    # --- 复核员处置三张待复核单 ---------------------------------------------
    review_notes = {
        "NWO-W6-DEMO-0002": (trial.VOID_ORDER, "开工 15:20 晚于 15:10 停发令，离线单不能覆盖许可，作废。"),
        "NWO-W6-DEMO-0004": (trial.RECONFIRM_ORIGINAL, "开工时点恰为 15:10:00，核对领单记录与设备时钟后确认在停发前作业，凭原单确认。"),
        "NWO-W6-DEMO-0005": (trial.VOID_ORDER, "开工 15:25 时许可已停，且无补批记录，移交复核后作废。"),
    }
    reviewed_orders = []
    for order in merge["orders"]:
        if order["status"] == trial.ORDER_REVIEW:
            decision, note = review_notes[order["order_no"]]
            order = trial.resolve_review(
                order, decision, note, reviewer_id="reviewer-demo", at=dt(16, 20),
            )
            reviewed_orders.append(order)

    report = {
        "scenario": "suowan-wheel-bench-W6 先松调辐帽配对试验（确定性演练）",
        "generated_at": datetime.now(UTC).isoformat(),
        "seed": SEED,
        "data_basis": "获批估时来自 fixture 61129 的 180 行合成观测经 Theil-Sen 评估的 30 条候排记录",
        "rule_parameters": {
            "missing_hours_range": [0, 3],
            "missing_minutes_range": [0, 180],
            "gate": "lower_bound_minutes > 0 (strict)",
            "analysis_grouping": "itt_by_lottery_assignment",
        },
        "pairing": {
            "pair_count": design["pair_count"],
            "paired_rim_count": design["paired_rim_count"],
            "bench_kind_counts": design["bench_kind_counts"],
            "unpaired": design["unpaired"],
            "pairs": [
                {
                    "pair_id": p["pair_id"],
                    "bench_kind": p["bench_kind"],
                    "estimate_gap_minutes": p["estimate_gap_minutes"],
                    "members": p["members"],
                    "lottery": assignments[p["pair_id"]]["draw"],
                    "new_rim_id": assignments[p["pair_id"]]["new_rim_id"],
                    "old_rim_id": assignments[p["pair_id"]]["old_rim_id"],
                }
                for p in design["pairs"]
            ],
        },
        "stages": [
            {"name": "partial_returns_3_missing", "at": trial.iso(T_PARTIAL),
             "evaluation": stage1, "permission_events": timeline_stage1,
             "issuance_attempt": issue_before_grant},
            {"name": "all_hours_returned_gate_passes", "at": trial.iso(T_RETURNED),
             "evaluation": stage2, "permission_events": timeline[:1]},
            {"name": "late_correction_revokes", "at": trial.iso(T_CORRECTION),
             "correction": {"rim_id": correction_rim, "previous_minutes": target_time,
                            "corrected_minutes": corrected_ledger[correction_rim],
                            "crossing_formula": "x = t + total_lower + 30"},
             "evaluation": stage3, "permission_events": timeline,
             "issuance_attempt": issue_after_revoke},
        ],
        "switches": with_switches["switches"],
        "per_protocol_reference": with_switches["per_protocol"],
        "permission_timeline": timeline,
        "order_reconciliation": {
            "merged_at": trial.iso(T_MERGE),
            "merge": {k: v for k, v in merge.items() if k != "orders"},
            "orders": merge["orders"],
            "review_resolutions": reviewed_orders,
        },
        "final_decision": {
            "initial_release": stage2["gate"]["released"],
            "after_late_correction": stage3["gate"]["released"],
            "current_issuance": "stopped" if not stage3["gate"]["released"] else "active",
            "confirmed_orders": merge["confirmed_orders"],
            "review_orders": merge["review_order_ids"],
        },
    }

    json_path = OUTPUT_DIR / "trial-report.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
                         encoding="utf-8")
    md_path = OUTPUT_DIR / "trial-report.md"
    md_path.write_text(render_markdown(report), encoding="utf-8")

    print("== 先松调辐帽配对试验演练 ==")
    print(f"配对 {design['pair_count']} 对，未配对 {len(design['unpaired'])} 轮："
          f"{[u['rim_id'] for u in design['unpaired']]}")
    print(f"阶段一(3 轮未回) 下界 {stage1['lower_bound_minutes']} min -> 放行={stage1['gate']['released']}")
    print(f"阶段二(工时补齐) 下界 {stage2['lower_bound_minutes']} min -> 放行={stage2['gate']['released']}")
    print(f"阶段三(更正 {correction_rim}: {target_time} -> {corrected_ledger[correction_rim]}) "
          f"下界 {stage3['lower_bound_minutes']} min -> 放行={stage3['gate']['released']}")
    print(f"许可时间线: {[(e['type'], e['at'][11:16]) for e in timeline]}")
    print(f"合并对账: 确认 {merge['confirmed_orders']}；复核 {merge['review_order_ids']}")
    print(f"产物: {json_path}\n      {md_path}")
    return 0


def render_markdown(report: dict) -> str:
    lines: list[str] = []
    add = lines.append
    add("# 先松调辐帽配对试验 · 演练报告")
    add("")
    add(f"- 情景：{report['scenario']}")
    add(f"- 抽签种子：`{report['seed']}`（可复算）")
    add(f"- 估时来源：{report['data_basis']}")
    add(f"- 缺工时口径：{report['rule_parameters']['missing_hours_range']} 小时 "
        f"= {report['rule_parameters']['missing_minutes_range']} 分钟")
    add(f"- 放行门槛：{report['rule_parameters']['gate']}")
    add(f"- 省时分组：{report['rule_parameters']['analysis_grouping']}")
    add("")
    add("## 1. 同类台架就近配对与抽签")
    add("")
    add(f"共 **{report['pairing']['pair_count']} 对**、"
        f"{report['pairing']['paired_rim_count']} 枚车圈；"
        f"台架计数 {report['pairing']['bench_kind_counts']}。")
    if report["pairing"]["unpaired"]:
        add("奇数台架组末位单列（不参与抽签）："
            + ", ".join(f"`{u['rim_id']}`({u['bench_kind']}, {u['estimate_minutes']:.2f} min)"
                        + (" ⚠超范围复测" if u.get("out_of_range") else "")
                        for u in report["pairing"]["unpaired"]))
    add("")
    add("⚠ 标记表示该轮测量超出历史范围（原流程交复测），其获批估时保留供对照，"
        "仍按规则参与配对并在设计中携带 `out_of_range` 标志。")
    add("")
    add("| 对 | 台架 | 左轮(估时) | 右轮(估时) | 估时差 | 抽签币 | 新法轮 | 旧法轮 |")
    add("|---|---|---|---|---|---|---|---|")
    for p in report["pairing"]["pairs"]:
        left, right = p["members"][0], p["members"][1]
        left_flag = " ⚠" if left.get("out_of_range") else ""
        right_flag = " ⚠" if right.get("out_of_range") else ""
        add(f"| {p['pair_id']} | {p['bench_kind']} "
            f"| `{left['rim_id']}`({left['estimate_minutes']:.2f}{left_flag}) "
            f"| `{right['rim_id']}`({right['estimate_minutes']:.2f}{right_flag}) "
            f"| {p['estimate_gap_minutes']:.2f} "
            f"| {p['lottery']['coin']}({p['lottery']['new_side']}新) "
            f"| `{p['new_rim_id']}` | `{p['old_rim_id']}` |")
    add("")
    add("## 2. 整批平均省时区间与放行决策（ITT 按抽签分组）")
    add("")
    add("| 阶段 | 时点 | 缺轮数 | 下界(min) | 上界(min) | 中点 | 点估计 | 结论 |")
    add("|---|---|---|---|---|---|---|---|")
    name_cn = {
        "partial_returns_3_missing": "① 3 轮工时未回",
        "all_hours_returned_gate_passes": "② 工时补齐",
        "late_correction_revokes": "③ 晚到更正入账",
    }
    for stage in report["stages"]:
        ev = stage["evaluation"]
        gate = "✅ 下界为正，放行" if ev["gate"]["released"] else "⛔ 下界非正，不放行/停发"
        add(f"| {name_cn[stage['name']]} | {stage['at'][11:16]} | {len(ev['missing_rim_ids'])} "
            f"| {ev['lower_bound_minutes']} | {ev['upper_bound_minutes']} "
            f"| {ev['midpoint_minutes']} | {ev['point_estimate_minutes']} | {gate} |")
    add("")
    c = report["stages"][2]["correction"]
    add(f"阶段③更正：`{c['rim_id']}` 工时 {c['previous_minutes']} → **{c['corrected_minutes']} min**"
        f"（{c['crossing_formula']}），整批下界转为 "
        f"{report['stages'][2]['evaluation']['lower_bound_minutes']} min，许可撤销、停发新法单。")
    add("")
    add("停发前后的发单闸门记录：")
    for idx, stage in enumerate(report["stages"]):
        if stage.get("issuance_attempt"):
            att = stage["issuance_attempt"]
            stage_label = name_cn[stage["name"]]
            target = att.get("order_no") or "放行前校验（无事件时间线）"
            add(f"- {stage_label}：`{target}` → `{att['code']}`：{att['message']}")
    add("")
    add("## 3. 中途换法（照实记录，不改变 ITT 分组）")
    add("")
    for sw in report["switches"]:
        for e in sw["events"]:
            add(f"- `{sw['rim_id']}`：抽签 `{sw['assigned_method']}` → 实际 `{e['to_method']}` "
                f"@ {e['at'][11:16]}；{e['note']}")
    pp = report["per_protocol_reference"]
    add("")
    add(f"per-protocol 参考区间（仅参考，门槛仍用 ITT）："
        f"新法实际组均值 [{pp['new_group']['mean_lower_minutes']}, {pp['new_group']['mean_upper_minutes']}] min"
        f"（缺 {pp['new_group']['missing_count']} 轮）；"
        f"旧法实际组 [{pp['old_group']['mean_lower_minutes']}, {pp['old_group']['mean_upper_minutes']}] min"
        f"（缺 {pp['old_group']['missing_count']} 轮）；"
        f"省时区间 [{pp['lower_bound_minutes']}, {pp['upper_bound_minutes']}] min。")
    add("")
    add("## 4. 许可时间线")
    add("")
    add("| 事件 | 时点 | 原因 |")
    add("|---|---|---|")
    for e in report["permission_timeline"]:
        add(f"| {e['type']} | {e['at']} | {e['reason']} |")
    add("")
    add("## 5. 断网新法单合并对账（按开工时点回读许可）")
    add("")
    add("| 新法单 | 车圈 | 开具 | 领取 | 开工时点 | 开工时许可 | 合并结论 | 复核处置 |")
    add("|---|---|---|---|---|---|---|---|")
    decisions = {d["order_no"]: d for d in report["order_reconciliation"]["merge"]["results"]}
    reviews = {o["order_no"]: o for o in report["order_reconciliation"]["review_resolutions"]}
    for o in report["order_reconciliation"]["orders"]:
        d = decisions[o["order_no"]]
        active = "有效" if d["permission_active_at_start"] else "已停发"
        outcome = "凭原单确认" if d["outcome"] == "confirmed" else "交复核"
        review = ""
        if o["order_no"] in reviews:
            ro = reviews[o["order_no"]]
            review = ("复核确认原单" if ro["review_decision"] == "confirm_original"
                      else "复核作废")
        add(f"| `{o['order_no']}` | `{o['rim_id']}` | {o['issued_at'][11:16]} "
            f"| {o['claimed_at'][11:16]} | {o['started_at'][11:16]} | {active} | {outcome} | {review or '—'} |")
    add("")
    fd = report["final_decision"]
    add("## 6. 最终结论")
    add("")
    add(f"- 工时补齐后整批平均省时下界为正，新法**获准放行**；")
    add(f"- 晚到更正入账后下界不再为正，系统**停发新法单**（当前状态：{fd['current_issuance']}）；")
    add(f"- 联网合并：凭原单确认 {len(fd['confirmed_orders'])} 张 "
        f"{fd['confirmed_orders']}；交复核 {len(fd['review_orders'])} 张 "
        f"{fd['review_orders']}，复核结论见上表。")
    add("")
    add("> 本报告由 `backend/scripts/trial_demo.py` 调用 `src.domain.trial` 确定性生成；"
        "配对与抽签可凭种子复算，规则测试见 `backend/tests/test_trial_domain.py`。")
    add("")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
