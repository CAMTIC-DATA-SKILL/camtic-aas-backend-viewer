"""계측용 분위수 통계."""

from __future__ import annotations

import math

DEFAULT_PERCENTILES = (50, 90, 95, 99)


def percentile(sorted_values: list[float], pct: float) -> float:
    """오름차순 정렬된 값에서 nearest-rank 분위수."""
    rank = max(1, math.ceil(pct / 100 * len(sorted_values)))
    return sorted_values[min(len(sorted_values), rank) - 1]


def percentile_stats(
    values: list[float], *, keys: tuple[int, ...] = DEFAULT_PERCENTILES
) -> dict[str, float] | None:
    """``{"p50": .., "p99": .., "max": ..}``. 값이 없으면 None."""
    if not values:
        return None
    ordered = sorted(values)
    out = {f"p{pct}": round(percentile(ordered, pct), 2) for pct in keys}
    out["max"] = round(ordered[-1], 2)
    return out


GRID_BUCKETS = ("1", "2", "3", "4", "5+")


def grid_stats(scans_us: list[int], nominal_ms: int) -> dict:
    """정렬된 스캔 시각(SourceTimestamp, us)의 간격을 SSOT 틱 격자에 대 본다.

    간격이 틱의 정수 배(오차 10%)면 격자 위, 아니면 ``offGrid`` 다. 격자 위 간격으로 평균 주기를 구한다.
    반환: histogram(1/2/3/4/5+/offGrid), intervalsMs, totalTicks, onGridMs, onGridTicks
    """
    nominal_us = max(1, int(nominal_ms)) * 1000
    tolerance_us = max(1000, round(nominal_us * 0.1))
    histogram = {key: 0 for key in GRID_BUCKETS}
    histogram["offGrid"] = 0
    intervals_ms: list[float] = []
    on_grid_ms = 0.0
    on_grid_ticks = 0
    total_ticks = 0
    for before, after in zip(scans_us, scans_us[1:]):
        gap = after - before
        ticks = max(1, round(gap / nominal_us))
        total_ticks += ticks
        intervals_ms.append(gap / 1000)
        if abs(gap - ticks * nominal_us) <= tolerance_us:
            histogram["5+" if ticks >= 5 else str(ticks)] += 1
            on_grid_ms += gap / 1000
            on_grid_ticks += ticks
        else:
            histogram["offGrid"] += 1
    return {
        "histogram": histogram,
        "intervalsMs": intervals_ms,
        "totalTicks": total_ticks,
        "onGridMs": on_grid_ms,
        "onGridTicks": on_grid_ticks,
    }
