"""Deterministic signal rules for the offline D1 strategy."""

from dataclasses import dataclass
from math import isfinite
from datetime import datetime

from ..analysis.indicators import TechnicalPoint

RULE_VERSION = "d1-ema-structure-v1"
VOLUME_CONFIRMATION = 1.5


@dataclass(frozen=True)
class Signal:
    kind: str
    available_at: datetime
    reasons: tuple[str, ...]
    rule_version: str = RULE_VERSION
    mode: str = "MOCK"


def strategy_version(volume_confirmation: float) -> str:
    if not isfinite(volume_confirmation) or volume_confirmation <= 0:
        raise ValueError("Volume confirmation must be finite and positive")
    return RULE_VERSION if volume_confirmation == VOLUME_CONFIRMATION else f"{RULE_VERSION}:volume={volume_confirmation}"


def evaluate(point: TechnicalPoint, *, volume_confirmation: float = VOLUME_CONFIRMATION) -> Signal | None:
    """Evaluate one already validated and closed point using only trailing data."""
    version = strategy_version(volume_confirmation)
    if point.trend is None or point.volume_ratio is None or point.resistance20_vnd is None or point.support20_vnd is None:
        return None
    bar = point.bar
    close = bar.close_vnd
    if close < point.support20_vnd:
        kind, reasons = "SELL_WARNING", ("CLOSE_BELOW_PRIOR_LOW20",)
    elif close > point.resistance20_vnd and point.trend == "UP" and point.volume_ratio >= volume_confirmation:
        kind, reasons = "BUY_SETUP", ("CLOSE_ABOVE_PRIOR_HIGH20", "EMA_UP_TREND", "VOLUME_CONFIRMED")
    elif bar.high_vnd > point.resistance20_vnd and close <= point.resistance20_vnd:
        kind, reasons = "WATCH", ("INTRADAY_BREAKOUT_REJECTED",)
    elif point.trend == "DOWN":
        kind, reasons = "SELL_WARNING", ("EMA_DOWN_TREND",)
    elif close > point.resistance20_vnd:
        reason = "VOLUME_NOT_CONFIRMED" if point.volume_ratio < volume_confirmation else "EMA_TREND_NOT_CONFIRMED"
        kind, reasons = "WATCH", ("CLOSE_ABOVE_PRIOR_HIGH20", reason)
    elif point.volume_ratio >= volume_confirmation:
        kind, reasons = "WATCH", ("HIGH_VOLUME_WITHOUT_PRICE_CONFIRMATION",)
    else:
        kind, reasons = "WATCH", ("NO_CONFIRMED_SETUP",)
    return Signal(kind, bar.closed_at, reasons, version)
