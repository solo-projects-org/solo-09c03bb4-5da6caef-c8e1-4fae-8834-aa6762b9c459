"""分段复核核心算法（纯函数，便于单测）。

规则
----
1. 只允许在「检修完工次日」切段：分段边界必须是某个完工日 + 1 天，且该日
   必须落在台账日期范围内（完工次日没有台账数据的完工日不产生边界）。
2. 每段至少有 ``min_reported`` 天实报（缺报日不计入）。
3. 各段以段内实报均值为基准（拟合值），段内平方差只统计实报日：
   ``SSE = Σ (x - 段均值)^2``，总平方差为各段之和。
4. 在所有恰好 ``k`` 段的可行切法中，用动态规划取总平方差最小的一套。

边界编号约定：N 个连续日期下标 0..N-1，段表示为 [start, end) 半开区间。
候选切段下标 c 表示新一段从日期 c 开始，即完工次日的下标。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional


@dataclass(frozen=True)
class Segment:
    index: int
    start_date: date
    end_date: date  # 含末日
    days: int
    reported_days: int
    missing_days: int
    mean_minutes: float
    sse: float
    cut_after_completed_date: Optional[date] = None  # 本段起点对应的完工日；首段为 None


@dataclass(frozen=True)
class SegmentationResult:
    feasible: bool
    reason: Optional[str]
    segments: tuple[Segment, ...]
    total_sse: Optional[float]
    k: int
    max_feasible_segments: int
    candidate_cuts: int


def _build_prefixes(minutes: list[Optional[int]]) -> tuple[list[int], list[int], list[float]]:
    """实报计数、实报和、实报平方和的前缀数组（长度 N+1）。"""
    n = len(minutes)
    cnt = [0] * (n + 1)
    total = [0] * (n + 1)
    sq = [0.0] * (n + 1)
    for i, value in enumerate(minutes):
        cnt[i + 1] = cnt[i]
        total[i + 1] = total[i]
        sq[i + 1] = sq[i]
        if value is not None:
            cnt[i + 1] += 1
            total[i + 1] += value
            sq[i + 1] += float(value) * value
    return cnt, total, sq


def _segment_cost(
    start: int,
    end: int,
    cnt: list[int],
    total: list[int],
    sq: list[float],
    min_reported: int,
) -> Optional[tuple[float, float, int]]:
    """返回 (SSE, 均值, 实报天数)；实报天数不足则 None（不可行段）。"""
    reported = cnt[end] - cnt[start]
    if reported < min_reported:
        return None
    seg_sum = total[end] - total[start]
    seg_sq = sq[end] - sq[start]
    mean = seg_sum / reported
    # Σ(x-mean)^2 = Σx² - (Σx)²/n；钳掉浮点误差产生的微小负数
    sse = max(0.0, seg_sq - seg_sum * seg_sum / reported)
    return sse, mean, reported


def find_best_segmentation(
    dates: list[date],
    minutes: list[Optional[int]],
    completed_dates: list[date],
    k: int,
    min_reported: int = 7,
) -> SegmentationResult:
    """求恰好 k 段、总平方差最小的可行分段。"""
    n = len(dates)
    if n == 0:
        return SegmentationResult(False, "台账为空，没有任何停运数据。", (), None, k, 0, 0)
    if k < 1:
        return SegmentationResult(False, "段数 k 必须为正整数。", (), None, k, 0, 0)

    date_index = {day: i for i, day in enumerate(dates)}

    # 候选切段下标：完工次日必须是台账中的某个日期；去重后升序
    cuts: set[int] = set()
    cut_from_completion: dict[int, date] = {}
    for completed in sorted(set(completed_dates)):
        next_day = completed + timedelta(days=1)
        idx = date_index.get(next_day)
        if idx is not None and idx > 0:
            cuts.add(idx)
            cut_from_completion[idx] = completed
    cuts_sorted = sorted(cuts)

    cnt, total, sq = _build_prefixes(minutes)

    # 首段 [0, c) 的可行性与代价
    first_cost: dict[int, tuple[float, float, int]] = {}
    for c in cuts_sorted + [n]:
        info = _segment_cost(0, c, cnt, total, sq, min_reported)
        if info is not None:
            first_cost[c] = info

    # dp[p][end] = 已切出 p 段、最后一段结束于 end（exclusive）时的最小总 SSE
    # parent[p][end] = 上一段的结束下标，用于回溯
    dp: list[dict[int, float]] = [dict()]
    parent: list[dict[int, int]] = [dict()]
    for end, (sse, _mean, _reported) in first_cost.items():
        dp[0][end] = sse

    max_possible = 1  # 至少能整段成一段时才成立
    if n not in first_cost:
        max_possible = 0

    # 逐层推进，始终算到候选边界允许的最大层数，保证 max_feasible_segments
    # 不受请求段数 k 影响（只换 k 再查时结果一致）
    max_layers = len(cuts_sorted) + 1
    for p in range(1, max_layers):
        layer_cost: dict[int, float] = {}
        layer_parent: dict[int, int] = {}
        # 段尾可以是下一个切点，也可以是台账末尾 n（最后一段）；
        # 结束于 n 的方案无法再延伸（没有 c > n），不会污染更深层
        candidate_ends = cuts_sorted + [n]
        for prev_end, prev_sse in dp[p - 1].items():
            for c in candidate_ends:
                if c <= prev_end:
                    continue
                info = _segment_cost(prev_end, c, cnt, total, sq, min_reported)
                if info is None:
                    continue
                candidate = prev_sse + info[0]
                if c not in layer_cost or candidate < layer_cost[c]:
                    layer_cost[c] = candidate
                    layer_parent[c] = prev_end
        dp.append(layer_cost)
        parent.append(layer_parent)
        if layer_cost:
            max_possible = p + 1

    if max_possible == 0:
        return SegmentationResult(
            False,
            f"整段台账实报天数不足 {min_reported} 天，无法形成任何分段。",
            (),
            None,
            k,
            0,
            len(cuts_sorted),
        )

    if k > max_possible:
        return SegmentationResult(
            False,
            (
                f"无可行分段：要求 {k} 段，但在只允许从完工次日切段、"
                f"每段至少 {min_reported} 天实报的约束下，最多只能切出 "
                f"{max_possible} 段（可用完工次日边界 {len(cuts_sorted)} 个）。"
            ),
            (),
            None,
            k,
            max_possible,
            len(cuts_sorted),
        )

    # 回溯最优切法（dp[k-1] 中只保留结束于 n 的完整方案）
    if n not in dp[k - 1]:
        # 理论上 k <= max_possible 时不会发生，防御性兜底
        return SegmentationResult(
            False,
            f"要求 {k} 段时不存在覆盖全部日期的可行切法。",
            (),
            None,
            k,
            max_possible,
            len(cuts_sorted),
        )

    boundaries: list[int] = [n]
    layer = k - 1
    end = n
    while layer > 0:
        prev_end = parent[layer][end]
        boundaries.append(prev_end)
        end = prev_end
        layer -= 1
    boundaries.append(0)
    boundaries.reverse()  # [b0=0, b1, ..., bk=n]

    segments: list[Segment] = []
    total_sse = 0.0
    for seg_idx in range(k):
        start, end = boundaries[seg_idx], boundaries[seg_idx + 1]
        sse, mean, reported = _segment_cost(start, end, cnt, total, sq, min_reported)  # type: ignore[assignment]
        days = end - start
        cut_completion = cut_from_completion.get(start) if start > 0 else None
        segments.append(
            Segment(
                index=seg_idx + 1,
                start_date=dates[start],
                end_date=dates[end - 1],
                days=days,
                reported_days=reported,
                missing_days=days - reported,
                mean_minutes=round(mean, 2),
                sse=round(sse, 2),
                cut_after_completed_date=cut_completion,
            )
        )
        total_sse += sse

    return SegmentationResult(
        feasible=True,
        reason=None,
        segments=tuple(segments),
        total_sse=round(total_sse, 2),
        k=k,
        max_feasible_segments=max_possible,
        candidate_cuts=len(cuts_sorted),
    )
