"""Trailing indicators for validated daily bars, with no provider or storage I/O."""

from dataclasses import dataclass
from typing import Sequence

from ..history import DailyBar


def ema(values: Sequence[int], period: int) -> list[float | None]:
    """Seed with the first period's SMA, then apply alpha = 2 / (period + 1)."""
    if period <= 0:
        raise ValueError("EMA period must be positive")
    if len(values) < period:
        return [None] * len(values)
    result = [None] * (period - 1)
    previous = sum(values[:period]) / period
    result.append(previous)
    alpha = 2 / (period + 1)
    for value in values[period:]:
        previous += alpha * (value - previous)
        result.append(previous)
    return result


@dataclass(frozen=True)
class TechnicalPoint:
    bar: DailyBar
    ema20: float | None
    ema50: float | None
    resistance20_vnd: int | None
    support20_vnd: int | None
    volume_ma20_shares: float | None
    volume_ratio: float | None
    trend: str | None


def technical_points(bars: Sequence[DailyBar]) -> list[TechnicalPoint]:
    closes = [bar.close_vnd for bar in bars]
    points = []
    for index, (bar, fast, slow) in enumerate(zip(bars, ema(closes, 20), ema(closes, 50), strict=True)):
        high = low = average = ratio = trend = None
        if index >= 20:
            preceding = bars[index - 20:index]
            high = max(candidate.high_vnd for candidate in preceding)
            low = min(candidate.low_vnd for candidate in preceding)
            average = sum(candidate.volume_shares for candidate in preceding) / 20
            if average:
                ratio = bar.volume_shares / average
        if fast is not None and slow is not None:
            if bar.close_vnd > fast > slow:
                trend = "UP"
            elif bar.close_vnd < fast < slow:
                trend = "DOWN"
            else:
                trend = "SIDEWAYS"
        points.append(TechnicalPoint(bar, fast, slow, high, low, average, ratio, trend))
    return points
