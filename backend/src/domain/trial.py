"""先松调辐帽配对试验的纯业务规则。

梭湾社区车队车坊想验证“先松调辐帽”能否节省工时。本模块把交接口径落成
不依赖数据库与 Web 框架的确定性函数，HTTP/持久化层只负责搬运与审计。

规则对照：

1. 配对：按获批估时（已审批发布的模型估时）把**同类台架**的车圈排序后
   就近相邻配对；每对抽签，一枚走新法 ``new``（先松调辐帽），另一枚走
   旧法 ``old``（常规流程）。
2. 换法：中途换法照实记入切换日志；省时统计始终按抽签分组（ITT），
   实际做法只用于单独的 per-protocol 参考指标，不改变门槛结论。
3. 缺工时：工时未回的轮，其工时按 ``[0, 3]`` 小时即 ``[0, 180]`` 分钟
   界定，逐对传播得到整批平均省时的精确区间 ``[lower, upper]``；
   **下界严格为正**（``lower > 0``）才放行新法。
4. 更正与停发：晚到的工时更正入账后按最新工时重算；下界不再为正即产生
   ``revoke`` 许可事件，此后不得新发新法单。许可事件构成时间线，可按任意
   时点回读。
5. 断网与合并：已领取（``claimed``）的新法单允许离线开工并记录开工时点；
   联网合并时按**开工时点**回读许可——该时点许可已停的工单交复核
   （``needs_review``），其余凭原单确认（``confirmed``）。
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

# --- 做法与状态常量 ---------------------------------------------------------

METHOD_NEW = "new"    # 先松调辐帽
METHOD_OLD = "old"    # 常规校正流程
METHODS = (METHOD_NEW, METHOD_OLD)

LOTTERY_SIDE_LEFT = "left"
LOTTERY_SIDE_RIGHT = "right"

#: 工时未回轮的保守工时范围（小时），题目口径为零到三小时。
MISSING_HOURS_LOW = 0.0
MISSING_HOURS_HIGH = 3.0
MINUTES_PER_HOUR = 60.0
MISSING_MINUTES_LOW = MISSING_HOURS_LOW * MINUTES_PER_HOUR   # 0
MISSING_MINUTES_HIGH = MISSING_HOURS_HIGH * MINUTES_PER_HOUR  # 180

#: 门槛比较前的数值精度（分钟），与领域层 number() 的舍入一致。
GATE_DECIMALS = 6

PERMISSION_GRANT = "grant"
PERMISSION_REVOKE = "revoke"

ORDER_ISSUED = "issued"
ORDER_CLAIMED = "claimed"
ORDER_STARTED = "started"
ORDER_CONFIRMED = "confirmed"
ORDER_REVIEW = "needs_review"
ORDER_VOIDED = "voided"

RECONFIRM_ORIGINAL = "confirm_original"
VOID_ORDER = "void_order"

#: 确定性抽签默认种子（演示与复算用；API 可显式传入）。
DEFAULT_LOTTERY_SEED = 20261202


class TrialRuleError(ValueError):
    """规则违例；``code`` 供 HTTP 层映射为稳定错误码。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


# --- 时间与数值工具 ---------------------------------------------------------

def to_utc(value: datetime | str | None) -> datetime | None:
    """把 ISO 字符串/朴素 datetime 归一为带时区的 UTC datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError as exc:
            raise TrialRuleError("bad_timestamp", f"无法解析时间: {value!r}") from exc
    else:
        raise TrialRuleError("bad_timestamp", f"不支持的时间类型: {type(value)!r}")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def iso(value: datetime | str | None) -> str | None:
    moment = to_utc(value)
    return moment.isoformat() if moment else None


def r6(value: float) -> float:
    return round(float(value), GATE_DECIMALS)


def _finite_minutes(value: Any, *, field: str, allow_none: bool = False) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise TrialRuleError("invalid_minutes", f"{field} 不能为空")
    try:
        minutes = float(value)
    except (TypeError, ValueError) as exc:
        raise TrialRuleError("invalid_minutes", f"{field} 必须是分钟数") from exc
    if not math.isfinite(minutes) or minutes < 0:
        raise TrialRuleError("invalid_minutes", f"{field} 必须是非负有限分钟数")
    return minutes


# --- 1. 同类台架就近配对 ----------------------------------------------------

def validate_rims(rims: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """校验配对输入：轮号唯一、台架类型非空、获批估时为非负有限数。"""
    if not rims:
        raise TrialRuleError("no_rims", "配对至少需要一个车圈")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, rim in enumerate(rims):
        rim_id = str(rim.get("rim_id") or rim.get("id") or "").strip()
        if not rim_id:
            raise TrialRuleError("invalid_rim", f"第 {index + 1} 个车圈缺少 rim_id")
        if rim_id in seen:
            raise TrialRuleError("duplicate_rim", f"车圈编号在批次内重复: {rim_id}")
        seen.add(rim_id)
        bench_kind = str(rim.get("bench_kind") or "").strip()
        if not bench_kind:
            raise TrialRuleError("invalid_bench_kind", f"车圈 {rim_id} 缺少台架类型")
        estimate = _finite_minutes(
            rim.get("estimate_minutes", rim.get("predicted_bench_minutes")),
            field=f"{rim_id}.estimate_minutes",
        )
        normalized.append({
            "rim_id": rim_id,
            "bench_kind": bench_kind,
            "estimate_minutes": estimate,
            "due_hours": rim.get("due_hours"),
            "out_of_range": bool(rim.get("out_of_range", rim.get("review", False))),
            "raw": dict(rim),
        })
    return normalized


def pair_rims(rims: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """同类台架内按获批估时升序、相邻就近配对。

    一维有序点上，相邻配对使配对内估时差距总和最小（等价于最近邻完美匹配）；
    同估时按 ``rim_id`` 打破平局以保证结果确定。每组若为奇数，排序末位车圈
    进入 ``unpaired``，不参与抽签与省时统计。
    """
    clean = validate_rims(rims)
    groups: dict[str, list[dict[str, Any]]] = {}
    for rim in clean:
        groups.setdefault(rim["bench_kind"], []).append(rim)

    pairs: list[dict[str, Any]] = []
    unpaired: list[dict[str, Any]] = []
    pair_seq = 0
    for bench_kind in sorted(groups):
        members = sorted(
            groups[bench_kind],
            key=lambda r: (r["estimate_minutes"], r["rim_id"]),
        )
        for position in range(0, len(members) - 1, 2):
            pair_seq += 1
            left, right = members[position], members[position + 1]
            pairs.append({
                "pair_id": f"P{pair_seq:03d}",
                "bench_kind": bench_kind,
                "pairing": "sorted_adjacent_nearest",
                "estimate_gap_minutes": r6(abs(right["estimate_minutes"] - left["estimate_minutes"])),
                "members": [
                    {
                        "rim_id": left["rim_id"],
                        "estimate_minutes": r6(left["estimate_minutes"]),
                        "sort_index": position,
                        "lottery_side": LOTTERY_SIDE_LEFT,
                        "out_of_range": left["out_of_range"],
                    },
                    {
                        "rim_id": right["rim_id"],
                        "estimate_minutes": r6(right["estimate_minutes"]),
                        "sort_index": position + 1,
                        "lottery_side": LOTTERY_SIDE_RIGHT,
                        "out_of_range": right["out_of_range"],
                    },
                ],
            })
        if len(members) % 2 == 1:
            leftover = members[-1]
            unpaired.append({
                "rim_id": leftover["rim_id"],
                "bench_kind": bench_kind,
                "estimate_minutes": r6(leftover["estimate_minutes"]),
                "reason": "odd_count_within_bench_kind",
                "out_of_range": leftover["out_of_range"],
            })

    if not pairs:
        raise TrialRuleError(
            "no_pairs",
            "没有可配对的车圈：每种台架至少需要两枚车圈（奇数余量单列）",
            {"unpaired": unpaired},
        )
    return {
        "pairing_method": "bench_kind_then_estimate_adjacent",
        "pair_count": len(pairs),
        "paired_rim_count": 2 * len(pairs),
        "bench_kind_counts": {
            kind: len(members) for kind, members in sorted(groups.items())
        },
        "pairs": pairs,
        "unpaired": unpaired,
    }


# --- 2. 每对抽签，各派一种做法 ---------------------------------------------

def draw_lots(pairing: Mapping[str, Any], seed: int = DEFAULT_LOTTERY_SEED) -> dict[str, Any]:
    """每对独立抽签：一枚授新法、另一枚授旧法。

    使用 ``random.Random(seed)`` 按 ``pair_id`` 顺序取币，同一 seed 结果
    完全可复算；抽签结果同时给出 ``coin`` 与 ``new_side`` 供审计。
    """
    try:
        seed_value = int(seed)
    except (TypeError, ValueError) as exc:
        raise TrialRuleError("bad_seed", "抽签种子必须是整数") from exc
    rng = random.Random(seed_value)
    assignments: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for pair in pairing["pairs"]:
        coin = rng.randrange(2)  # 0 -> 左枚新法；1 -> 右枚新法
        new_index = coin
        old_index = 1 - coin
        members = pair["members"]
        new_member, old_member = members[new_index], members[old_index]
        draw = {"seed": seed_value, "coin": coin, "new_side": new_member["lottery_side"]}
        assignments.append({
            "pair_id": pair["pair_id"],
            "bench_kind": pair["bench_kind"],
            "draw": draw,
            "new_rim_id": new_member["rim_id"],
            "old_rim_id": old_member["rim_id"],
        })
        for member, method in ((new_member, METHOD_NEW), (old_member, METHOD_OLD)):
            rows.append({
                "pair_id": pair["pair_id"],
                "rim_id": member["rim_id"],
                "bench_kind": pair["bench_kind"],
                "estimate_minutes": member["estimate_minutes"],
                "lottery_side": member["lottery_side"],
                "assigned_method": method,
            })
    return {"seed": seed_value, "assignment_count": len(rows), "assignments": assignments, "rows": rows}


def design_trial(rims: Sequence[Mapping[str, Any]], seed: int = DEFAULT_LOTTERY_SEED) -> dict[str, Any]:
    """配对 + 抽签的一站式纯函数，返回可直接落库的设计文档。"""
    pairing = pair_rims(rims)
    lottery = draw_lots(pairing, seed)
    return {**pairing, "lottery": lottery, "assignment_rows": lottery["rows"]}


# --- 3. 换法记录（照实记；分析仍按抽签分组）---------------------------------

def apply_switch_log(
    assignment_rows: Sequence[Mapping[str, Any]],
    switches: Sequence[Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """把换法事件折叠为每个轮的实际做法映射。

    每条切换需包含 ``rim_id`` 与 ``to_method``；同一轮以最后一条为准。
    返回 ``rim_id -> {actual_method, switched, switch_count, events}``。
    """
    by_rim: dict[str, dict[str, Any]] = {
        row["rim_id"]: {
            "assigned_method": row["assigned_method"],
            "actual_method": row["assigned_method"],
            "switched": False,
            "switch_count": 0,
            "events": [],
        }
        for row in assignment_rows
    }
    for event in switches or []:
        rim_id = str(event.get("rim_id") or "").strip()
        if rim_id not in by_rim:
            raise TrialRuleError("switch_unknown_rim", f"换法记录指向未入试验的车圈: {rim_id}")
        to_method = event.get("to_method")
        if to_method not in METHODS:
            raise TrialRuleError("bad_method", f"换法目标做法非法: {to_method!r}")
        record = {
            "rim_id": rim_id,
            "to_method": to_method,
            "at": iso(event.get("at")),
            "note": str(event.get("note") or ""),
        }
        entry = by_rim[rim_id]
        entry["events"].append(record)
        entry["actual_method"] = to_method
        entry["switch_count"] += 1
        entry["switched"] = True
    return by_rim


# --- 4. 缺工时区间与整批平均省时 -------------------------------------------

def missing_bounds(
    missing_hours_low: float = MISSING_HOURS_LOW,
    missing_hours_high: float = MISSING_HOURS_HIGH,
) -> tuple[float, float]:
    low_h = float(missing_hours_low)
    high_h = float(missing_hours_high)
    if not (math.isfinite(low_h) and math.isfinite(high_h)) or low_h < 0 or high_h < low_h:
        raise TrialRuleError("bad_missing_range", "缺工时范围必须满足 0 <= 下界 <= 上界（小时）")
    return low_h * MINUTES_PER_HOUR, high_h * MINUTES_PER_HOUR


def pair_saving_interval(
    new_minutes: float | None,
    old_minutes: float | None,
    missing_range: tuple[float, float] = (MISSING_MINUTES_LOW, MISSING_MINUTES_HIGH),
) -> dict[str, Any]:
    """单对省时 ``d = t_old - t_new``（正=新法省时）的精确区间。

    未回工时（``None``）按 ``missing_range`` 界定：
    ``d`` 的下界用旧法工时取下界、新法工时取上界；上界反之。
    """
    miss_low, miss_high = missing_range
    tn = None if new_minutes is None else _finite_minutes(new_minutes, field="new_minutes")
    to = None if old_minutes is None else _finite_minutes(old_minutes, field="old_minutes")
    new_lo = tn if tn is not None else miss_low
    new_hi = tn if tn is not None else miss_high
    old_lo = to if to is not None else miss_low
    old_hi = to if to is not None else miss_high
    lower = old_lo - new_hi
    upper = old_hi - new_lo
    point_new = tn if tn is not None else (miss_low + miss_high) / 2
    point_old = to if to is not None else (miss_low + miss_high) / 2
    return {
        "lower_minutes": r6(lower),
        "upper_minutes": r6(upper),
        "midpoint_minutes": r6((lower + upper) / 2),
        "point_minutes": r6(point_old - point_new),
        "new_missing": tn is None,
        "old_missing": to is None,
    }


def _pair_map(assignment_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    pairs: dict[str, dict[str, str]] = {}
    for row in assignment_rows:
        pair_id = row["pair_id"]
        slot = pairs.setdefault(pair_id, {})
        method = row["assigned_method"]
        if method not in METHODS:
            raise TrialRuleError("bad_method", f"抽签分组含非法做法: {method!r}")
        if method in slot:
            raise TrialRuleError("pair_assignment_invalid", f"对 {pair_id} 中同一做法出现多枚车圈")
        slot[method] = row["rim_id"]
    for pair_id, slot in pairs.items():
        if set(slot) != set(METHODS):
            raise TrialRuleError("pair_assignment_invalid", f"对 {pair_id} 未各派一种做法")
    return pairs


def evaluate_itt(
    assignment_rows: Sequence[Mapping[str, Any]],
    minutes_by_rim: Mapping[str, float | None],
    *,
    missing_hours: tuple[float, float] = (MISSING_HOURS_LOW, MISSING_HOURS_HIGH),
) -> dict[str, Any]:
    """按抽签分组计算整批平均省时区间（门槛依据，ITT）。

    ``minutes_by_rim`` 中缺失键或值为 ``None`` 表示工时未回。
    返回每对区间、整批 ``[lower, upper]``、门槛结论与缺轮清单。
    """
    missing_range = missing_bounds(*missing_hours)
    pair_map = _pair_map(assignment_rows)
    pair_reports: list[dict[str, Any]] = []
    missing_rim_ids: list[str] = []
    lower_sum = 0.0
    upper_sum = 0.0
    point_sum = 0.0

    for pair_id in sorted(pair_map):
        slot = pair_map[pair_id]
        new_id, old_id = slot[METHOD_NEW], slot[METHOD_OLD]
        new_minutes = minutes_by_rim.get(new_id)
        old_minutes = minutes_by_rim.get(old_id)
        if new_minutes is None:
            missing_rim_ids.append(new_id)
        if old_minutes is None:
            missing_rim_ids.append(old_id)
        interval = pair_saving_interval(new_minutes, old_minutes, missing_range)
        lower_sum += interval["lower_minutes"]
        upper_sum += interval["upper_minutes"]
        point_sum += interval["point_minutes"]
        pair_reports.append({
            "pair_id": pair_id,
            "bench_kind": next(
                row["bench_kind"] for row in assignment_rows if row["pair_id"] == pair_id
            ),
            "new_rim_id": new_id,
            "old_rim_id": old_id,
            "new_minutes": None if new_minutes is None else r6(float(new_minutes)),
            "old_minutes": None if old_minutes is None else r6(float(old_minutes)),
            **interval,
        })

    count = len(pair_map)
    lower_mean = lower_sum / count
    upper_mean = upper_sum / count
    point_mean = point_sum / count
    lower_r, upper_r = r6(lower_mean), r6(upper_mean)
    released = lower_r > 0  # 下界严格为正才放行；恰为 0 不放行
    return {
        "basis": "itt_by_lottery_assignment",
        "metric": "mean_pair_saving_minutes",
        "sign_convention": "positive_means_new_method_saves_minutes",
        "pair_count": count,
        "rim_count": 2 * count,
        "missing_hours_range": list(missing_hours),
        "missing_minutes_range": list(missing_range),
        "missing_rim_ids": sorted(set(missing_rim_ids)),
        "missing_pair_count": sum(1 for p in pair_reports if p["new_missing"] or p["old_missing"]),
        "lower_bound_minutes": lower_r,
        "upper_bound_minutes": upper_r,
        "midpoint_minutes": r6((lower_r + upper_r) / 2),
        "point_estimate_minutes": r6(point_mean),
        "total_lower_minutes": r6(lower_sum),
        "total_upper_minutes": r6(upper_sum),
        "pair_intervals": pair_reports,
        "gate": {
            "rule": "lower_bound_minutes > 0",
            "threshold": 0.0,
            "strict": True,
            "lower_bound_minutes": lower_r,
            "released": released,
            "decision": PERMISSION_GRANT if released else PERMISSION_REVOKE,
        },
    }


def evaluate_per_protocol(
    assignment_rows: Sequence[Mapping[str, Any]],
    minutes_by_rim: Mapping[str, float | None],
    actual_by_rim: Mapping[str, Mapping[str, Any]],
    *,
    missing_hours: tuple[float, float] = (MISSING_HOURS_LOW, MISSING_HOURS_HIGH),
) -> dict[str, Any]:
    """按**实际做法**分组的参考区间（换法照实记，但不参与放行门槛）。"""
    miss_low, miss_high = missing_bounds(*missing_hours)
    groups: dict[str, list[str]] = {METHOD_NEW: [], METHOD_OLD: []}
    for row in assignment_rows:
        actual = actual_by_rim[row["rim_id"]]["actual_method"]
        groups[actual].append(row["rim_id"])

    def group_interval(rim_ids: Sequence[str]) -> dict[str, float]:
        known = [float(minutes_by_rim[rid]) for rid in rim_ids if minutes_by_rim.get(rid) is not None]
        missing_count = len(rim_ids) - len(known)
        known_sum = math.fsum(known)
        n = len(rim_ids) or 1
        return {
            "mean_lower": (known_sum + missing_count * miss_low) / n,
            "mean_upper": (known_sum + missing_count * miss_high) / n,
            "missing_count": missing_count,
            "known_count": len(known),
        }

    new_g = group_interval(groups[METHOD_NEW])
    old_g = group_interval(groups[METHOD_OLD])
    lower = old_g["mean_lower"] - new_g["mean_upper"]
    upper = old_g["mean_upper"] - new_g["mean_lower"]

    def group_view(rim_ids, stats):
        return {
            "rim_ids": sorted(rim_ids),
            "mean_lower_minutes": r6(stats["mean_lower"]),
            "mean_upper_minutes": r6(stats["mean_upper"]),
            "known_count": stats["known_count"],
            "missing_count": stats["missing_count"],
        }

    return {
        "basis": "per_protocol_actual_method_reference_only",
        "gate_uses": "itt_by_lottery_assignment",
        "new_group": group_view(groups[METHOD_NEW], new_g),
        "old_group": group_view(groups[METHOD_OLD], old_g),
        "lower_bound_minutes": r6(lower),
        "upper_bound_minutes": r6(upper),
    }


def evaluate_trial(
    design: Mapping[str, Any],
    minutes_by_rim: Mapping[str, float | None],
    switches: Sequence[Mapping[str, Any]] | None = None,
    *,
    missing_hours: tuple[float, float] = (MISSING_HOURS_LOW, MISSING_HOURS_HIGH),
) -> dict[str, Any]:
    """汇总一次完整评估：ITT 门槛 + 换法记录 + per-protocol 参考。"""
    rows = design.get("assignment_rows") or design.get("rows")
    if not rows:
        raise TrialRuleError("empty_design", "试验设计缺少抽签分组行")
    actual_by_rim = apply_switch_log(rows, switches)
    itt = evaluate_itt(rows, minutes_by_rim, missing_hours=missing_hours)
    per_protocol = evaluate_per_protocol(rows, minutes_by_rim, actual_by_rim, missing_hours=missing_hours)
    switched = [
        {
            "rim_id": rid,
            "assigned_method": info["assigned_method"],
            "actual_method": info["actual_method"],
            "switch_count": info["switch_count"],
            "events": info["events"],
        }
        for rid, info in sorted(actual_by_rim.items())
        if info["switched"]
    ]
    return {
        "itt": itt,
        "gate": itt["gate"],
        "per_protocol": per_protocol,
        "switches": switched,
    }


# --- 5. 许可时间线（放行 / 停发）与按开工时点回读 ---------------------------

def permission_edge(
    currently_active: bool,
    gate_released: bool,
    at: datetime | str,
    reason: str,
    ref: str | None = None,
) -> dict[str, Any] | None:
    """门槛状态相对当前许可发生翻转时，生成一条许可事件；否则返回 None。"""
    if gate_released == currently_active:
        return None
    event_type = PERMISSION_GRANT if gate_released else PERMISSION_REVOKE
    return {"type": event_type, "at": iso(at), "reason": reason, "ref": ref}


def build_permission_timeline(
    evaluations: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """把一串按时间排序的门槛评估折叠为 grant/revoke 事件时间线。

    每个评估需含 ``at`` 与 ``released``（或直接给 ``gate``）。重复/未翻转
    的评估不产生事件。
    """
    events: list[dict[str, Any]] = []
    active = False  # 试验在首次下界为正之前不持有新法许可
    for item in sorted(evaluations, key=lambda e: to_utc(e["at"]) or datetime.min.replace(tzinfo=timezone.utc)):
        released = bool(item.get("released", item.get("gate", {}).get("released")))
        edge = permission_edge(
            active, released, item["at"],
            reason=str(item.get("reason") or ("gate_passed" if released else "gate_failed")),
            ref=item.get("ref"),
        )
        if edge is not None:
            events.append(edge)
            active = released
    return events


def permission_active_at(events: Sequence[Mapping[str, Any]], at: datetime | str) -> bool:
    """回读 ``at`` 时点生效的许可：重放所有 ``event_at <= at`` 的事件。

    同一时点的 revoke 视为在该时点已停发（开工时间等于停发时间按停发处理，
    保守地交复核）。
    """
    moment = to_utc(at)
    if moment is None:
        raise TrialRuleError("bad_timestamp", "回读许可需要明确时点")
    active = False
    for event in sorted(events, key=lambda e: to_utc(e["at"]) or moment):
        event_at = to_utc(event.get("at"))
        if event_at is not None and event_at <= moment:
            active = event["type"] == PERMISSION_GRANT
        else:
            break
    return active


def current_permission(events: Sequence[Mapping[str, Any]], now: datetime | str | None = None) -> dict[str, Any]:
    moment = to_utc(now) or datetime.now(timezone.utc)
    active = permission_active_at(events, moment)
    last = events[-1] if events else None
    return {"active": active, "at": iso(moment), "last_event": last}


def ensure_issuable(events: Sequence[Mapping[str, Any]], at: datetime | str | None = None) -> None:
    """发新法单前的许可闸门；停发状态下抛出 ``issuance_stopped``。"""
    moment = at or datetime.now(timezone.utc)
    if not permission_active_at(events, moment):
        raise TrialRuleError(
            "issuance_stopped",
            "新法许可当前未生效（下界不再为正或尚未放行），停发新法单",
            {"at": iso(moment), "last_event": events[-1] if events else None},
        )


# --- 6. 新法单生命周期与断网合并对账 ----------------------------------------

def format_order_no(trial_code: str, seq: int) -> str:
    return f"NWO-{trial_code}-{seq:04d}"


def create_order(
    order_no: str,
    trial_id: str,
    pair_id: str,
    rim_id: str,
    issued_at: datetime | str,
    *,
    created_by: str | None = None,
    events: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """开具一张新法单（仅面向抽签分到 ``new`` 的轮）。

    许可时间线为必查项：开具时点若不处于放行状态，直接抛
    ``issuance_stopped``（服务层也会先做一次闸门校验）。
    """
    moment = to_utc(issued_at)
    ensure_issuable(events, moment)
    return {
        "order_no": order_no,
        "trial_id": str(trial_id),
        "pair_id": pair_id,
        "rim_id": rim_id,
        "assigned_method": METHOD_NEW,
        "status": ORDER_ISSUED,
        "issued_at": iso(moment),
        "claimed_at": None,
        "started_at": None,
        "offline": False,
        "reconciled_at": None,
        "reconciliation": None,
        "review_decision": None,
        "review_note": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "created_by": created_by,
    }


def claim_order(order: Mapping[str, Any], claimed_at: datetime | str) -> dict[str, Any]:
    """工人领取新法单（联网领取，之后方可断网凭单开工）。"""
    if order["status"] != ORDER_ISSUED:
        raise TrialRuleError(
            "order_not_issuable",
            f"工单 {order['order_no']} 当前状态 {order['status']}，不可领取",
        )
    updated = dict(order)
    updated["status"] = ORDER_CLAIMED
    updated["claimed_at"] = iso(claimed_at)
    return updated


def start_order(
    order: Mapping[str, Any],
    started_at: datetime | str,
    *,
    offline: bool = True,
) -> dict[str, Any]:
    """凭已领单开工；未领取的单不允许开工（断网也不行）。

    重复提交同一开工时点视为幂等，返回原单并标记 ``duplicate``。
    """
    moment = iso(started_at)
    if order["status"] in (ORDER_STARTED, ORDER_CONFIRMED, ORDER_REVIEW):
        if order.get("started_at") == moment:
            updated = dict(order)
            updated["duplicate"] = True
            return updated
        raise TrialRuleError("order_already_started", f"工单 {order['order_no']} 已开工")
    if order["status"] != ORDER_CLAIMED:
        raise TrialRuleError(
            "order_not_claimed",
            f"工单 {order['order_no']} 尚未领取，不能凭单开工",
        )
    updated = dict(order)
    updated["status"] = ORDER_STARTED
    updated["started_at"] = moment
    updated["offline"] = bool(offline)
    updated["duplicate"] = False
    return updated


def reconcile_order(
    order: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    merged_at: datetime | str | None = None,
) -> dict[str, Any]:
    """联网合并时按**开工时点**回读许可并给出对账结论。

    - 开工时点许可有效 → ``confirmed``：凭原单确认；
    - 开工时点许可已停 → ``needs_review``：交复核。
    """
    started_at = order.get("started_at")
    if not started_at:
        raise TrialRuleError("order_not_started", f"工单 {order['order_no']} 没有开工时点，无法合并对账")
    active_at_start = permission_active_at(events, started_at)
    merged_moment = iso(merged_at) or iso(datetime.now(timezone.utc))
    updated = dict(order)
    updated["reconciled_at"] = merged_moment
    if active_at_start:
        updated["status"] = ORDER_CONFIRMED
        updated["reconciliation"] = ORDER_CONFIRMED
        outcome = ORDER_CONFIRMED
        reason = "开工时点新法许可有效，凭原单确认"
    else:
        updated["status"] = ORDER_REVIEW
        updated["reconciliation"] = ORDER_REVIEW
        outcome = ORDER_REVIEW
        reason = "开工时点新法单已停发，移交复核"
    updated["duplicate"] = False
    return {
        "order": updated,
        "decision": {
            "order_no": order["order_no"],
            "outcome": outcome,
            "permission_active_at_start": active_at_start,
            "started_at": started_at,
            "reconciled_at": merged_moment,
            "reason": reason,
        },
    }


def reconcile_starts(
    orders: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    *,
    merged_at: datetime | str | None = None,
) -> dict[str, Any]:
    """批量合并离线开工记录，返回确认/复核清单。"""
    results: list[dict[str, Any]] = []
    updated_orders: list[dict[str, Any]] = []
    for order in orders:
        reconciled = reconcile_order(order, events, merged_at=merged_at)
        updated_orders.append(reconciled["order"])
        results.append(reconciled["decision"])
    return {
        "merged_count": len(results),
        "confirmed_orders": [d["order_no"] for d in results if d["outcome"] == ORDER_CONFIRMED],
        "review_order_ids": [d["order_no"] for d in results if d["outcome"] == ORDER_REVIEW],
        "results": results,
        "orders": updated_orders,
    }


def resolve_review(
    order: Mapping[str, Any],
    decision: str,
    note: str,
    *,
    reviewer_id: str,
    at: datetime | str | None = None,
) -> dict[str, Any]:
    """复核员对“开工时已停发”的工单给出最终处置：凭原单确认或作废。"""
    if order.get("status") != ORDER_REVIEW:
        raise TrialRuleError("review_not_open", f"工单 {order['order_no']} 不在待复核状态")
    if decision not in (RECONFIRM_ORIGINAL, VOID_ORDER):
        raise TrialRuleError("bad_review_decision", f"复核结论非法: {decision!r}")
    note = str(note or "").strip()
    if not 8 <= len(note) <= 600:
        raise TrialRuleError("bad_review_note", "复核说明长度需在 8–600 字之间")
    updated = dict(order)
    updated["status"] = ORDER_CONFIRMED if decision == RECONFIRM_ORIGINAL else ORDER_VOIDED
    updated["review_decision"] = decision
    updated["review_note"] = note
    updated["reviewed_by"] = str(reviewer_id)
    updated["reviewed_at"] = iso(at or datetime.now(timezone.utc))
    return updated


# --- 7. 面向脚本/校验的整包情景评估 ----------------------------------------

def summarize(
    design: Mapping[str, Any],
    minutes_by_rim: Mapping[str, float | None],
    switches: Sequence[Mapping[str, Any]] | None = None,
    *,
    seed: int = DEFAULT_LOTTERY_SEED,
    missing_hours: tuple[float, float] = (MISSING_HOURS_LOW, MISSING_HOURS_HIGH),
) -> dict[str, Any]:
    """一次性产出配对、抽签、ITT 区间、门槛与换法参考的完整摘要。"""
    evaluation = evaluate_trial(design, minutes_by_rim, switches, missing_hours=missing_hours)
    return {
        "seed": seed,
        "pair_count": design["pair_count"],
        "unpaired": design.get("unpaired", []),
        "assignment_rows": design["assignment_rows"],
        "evaluation": evaluation,
    }
