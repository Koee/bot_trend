"""Trailing indicators for validated daily bars, with no provider or storage I/O."""

from dataclasses import dataclass, replace
from datetime import date
from math import isfinite, log, sqrt
from statistics import stdev
from typing import Mapping, Sequence

from ..history import DailyBar


def ema(values: Sequence[int | float], period: int) -> list[float | None]:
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
    ema200: float | None = None
    rsi14: float | None = None
    macd: float | None = None
    macd_signal: float | None = None
    macd_histogram: float | None = None
    atr14_vnd: float | None = None
    obv_shares: int = 0
    volatility20_pct: float | None = None
    drawdown_pct: float = 0
    relative_strength20_pct: float | None = None


def _wilder(values, period=14):
    if len(values) < period:
        return [None] * len(values)
    average = sum(values[:period]) / period
    result = [None] * (period - 1) + [average]
    for value in values[period:]:
        average += (value - average) / period
        result.append(average)
    return result


def technical_points(
    bars: Sequence[DailyBar], *, benchmark_closes: Mapping[date, float] | None = None, include_extended=True,
) -> list[TechnicalPoint]:
    """Use trailing observations. Benchmark values must represent the same closed sessions and return basis."""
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
    if not include_extended:
        return points
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains = [None] + _wilder([max(change, 0) for change in changes])
    losses = [None] + _wilder([max(-change, 0) for change in changes])
    true_ranges = [max(bar.high_vnd - bar.low_vnd, abs(bar.high_vnd - previous), abs(bar.low_vnd - previous))
                   for bar, previous in zip(bars[1:], closes)]
    atr = [None] + _wilder(true_ranges)
    macd = [fast - slow for fast, slow in zip(ema(closes, 12), ema(closes, 26), strict=True)
            if fast is not None and slow is not None]
    macd = [None] * min(25, len(bars)) + macd
    macd_signal = [None] * min(25, len(bars)) + ema(macd[25:], 9)
    long_trend = ema(closes, 200)
    returns = [log(b / a) for a, b in zip(closes, closes[1:])]
    peak = obv = 0
    for index, point in enumerate(points):
        bar = point.bar
        volatility = relative = rsi = None
        peak = max(peak, bar.close_vnd)
        if index:
            change = changes[index - 1]
            obv += (int(change > 0) - int(change < 0)) * bar.volume_shares
        gain, loss = gains[index], losses[index]
        if gain is not None and loss is not None:
            rsi = 100 * gain / (gain + loss) if gain + loss else 50.0
        if index >= 20:
            volatility = 100 * sqrt(252) * stdev(returns[index - 20:index])
            if benchmark_closes:
                benchmark = [benchmark_closes.get(item.session_date) for item in bars[index - 20:index + 1]]
                if all(value is not None and isfinite(value) and value > 0 for value in benchmark):
                    relative = 100 * ((closes[index] / closes[index - 20]) / (benchmark[-1] / benchmark[0]) - 1)
        line, signal = macd[index], macd_signal[index]
        points[index] = replace(
            point,
            ema200=long_trend[index], rsi14=rsi, macd=line, macd_signal=signal,
            macd_histogram=line - signal if line is not None and signal is not None else None,
            atr14_vnd=atr[index], obv_shares=obv, volatility20_pct=volatility,
            drawdown_pct=100 * (bar.close_vnd / peak - 1), relative_strength20_pct=relative,
        )
    return points
