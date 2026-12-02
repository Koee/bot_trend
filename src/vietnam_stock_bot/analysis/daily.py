"""Offline D1 analysis over validated, session-aligned MOCK candles."""

from dataclasses import asdict
from datetime import date, datetime, timezone
from typing import Iterable, Mapping

from ..history import DailyBar, MARKET_TZ
from ..market.time_window import reporting_dates
from ..signals.engine import RULE_VERSION, evaluate
from .indicators import technical_points


def analyze_mock_d1(
    bars: Iterable[DailyBar],
    sessions: Mapping[date, tuple[datetime, datetime]],
    *,
    symbol: str,
    exchange: str | None = "HOSE",
    as_of: datetime | None = None,
    window_days: int = 7,
    history_lookback_sessions: int = 200,
    source: str = "MOCK",
    benchmark_closes: Mapping[date, float] | None = None,
) -> dict:
    if source not in {"MOCK", "DNSE"}:
        raise ValueError("Unsupported D1 source")
    mode = "MOCK" if source == "MOCK" else "LIVE"
    if benchmark_closes is not None and mode != "MOCK":
        raise ValueError("A benchmark requires an independently verified LIVE source")
    valid = "MOCK" if mode == "MOCK" else "VALID"
    as_of = datetime.now(timezone.utc) if as_of is None else as_of
    start, end = reporting_dates(as_of, window_days)
    if type(history_lookback_sessions) is not int or history_lookback_sessions <= 0:
        raise ValueError("D1 analysis requires a positive lookback target")
    closed = sorted(day for day, (_, closing) in sessions.items() if closing <= as_of)
    expected = closed[-history_lookback_sessions:]
    result = {
        "symbol": symbol, "exchange": exchange, "timeframe": "D1", "source": source, "mode": mode,
        "price_unit": "VND", "volume_unit": "shares",
        "as_of": as_of.astimezone(MARKET_TZ).isoformat(), "rule_version": RULE_VERSION,
        "window_start": start.isoformat(), "window_end": end.isoformat(),
        "latest_closed_session": expected[-1].isoformat() if expected else None,
        "history_target_sessions": history_lookback_sessions,
        "history_sessions_used": 0, "missing_sessions": [], "latest": None,
        "window_summary": None, "points": [], "latest_signal": None,
    }
    if not sessions or not min(sessions) <= end <= max(sessions):
        return result | {"status": "NO_DATA", "reason": "CALENDAR_OUT_OF_RANGE"}
    if not expected:
        return result | {"status": "NO_DATA", "reason": "NO_CLOSED_SESSION"}

    # Only the trailing observation horizon is validated. A later candle must not
    # influence an earlier result, even if its payload is malformed.
    by_day = {}
    for bar in bars:
        day = bar.session_date
        if day < expected[0] or day > end:
            continue
        reference = sessions.get(day)
        if reference and reference[1] > as_of:
            continue
        if reference is None or day in by_day:
            return result | {"status": "INVALID", "reason": "UNEXPECTED_OR_DUPLICATE_SESSION"}
        try:
            bar.validate(expected[0], expected[-1], as_of)
            if (bar.opened_at, bar.closed_at) != reference:
                raise ValueError("Bar times differ from reference session")
        except (ValueError, TypeError, AttributeError):
            return result | {"status": "INVALID", "reason": "INVALID_OHLCV_OR_SESSION_TIMES"}
        by_day[day] = bar
    result["history_sessions_used"] = len(by_day)
    if not by_day:
        return result | {"status": "NO_DATA", "reason": "NO_OBSERVED_CLOSED_BARS"}
    first_bar = min(by_day)
    missing = [day for day in expected if day >= first_bar and day not in by_day]
    result["missing_sessions"] = [day.isoformat() for day in missing]
    if expected[-1] not in by_day:
        return result | {"status": "STALE", "reason": "LATEST_CLOSED_SESSION_MISSING"}
    if missing:
        return result | {"status": "INCOMPLETE", "reason": "GAP_IN_CLOSED_SESSIONS"}

    observations = [by_day[day] for day in expected if day in by_day]
    points = technical_points(observations, benchmark_closes=benchmark_closes)
    summary = _window_summary(observations, closed, start)
    if summary["status"] == "MOCK":
        summary["status"] = valid
    result.update(latest=asdict(points[-1]), window_summary=summary)
    latest_signal = evaluate(points[-1])
    if latest_signal is None:
        reason = "EMA50_REQUIRES_50_SESSIONS" if len(points) < 50 else "VOLUME_BASELINE_UNAVAILABLE"
        result.update(status="INSUFFICIENT_DATA", reason=reason)
    else:
        result.update(status=valid, reason=None, latest_signal=asdict(latest_signal) | {"mode": mode})

    for point in points:
        if point.bar.session_date >= start:
            signal = evaluate(point)
            result["points"].append(asdict(point) | {"signal": asdict(signal) | {"mode": mode} if signal else None})
    return result


def _window_summary(bars: list[DailyBar], closed: list[date], start: date) -> dict:
    expected = [day for day in closed if day >= start]
    selected = [bar for bar in bars if bar.session_date >= start]
    baseline = next((bar for bar in reversed(bars) if bar.session_date < start), None)
    if not expected or [bar.session_date for bar in selected] != expected or baseline is None:
        return {"status": "INSUFFICIENT_DATA", "reason": "WINDOW_OR_PREVIOUS_CLOSE_MISSING"}

    close = selected[-1].close_vnd
    change = close - baseline.close_vnd
    volume = sum(bar.volume_shares for bar in selected)
    return {
        "status": "MOCK", "sessions": len(selected), "previous_close_vnd": baseline.close_vnd,
        "latest_close_vnd": close, "change_vnd": change,
        "change_percent": 100 * change / baseline.close_vnd,
        "high_vnd": max(bar.high_vnd for bar in selected),
        "low_vnd": min(bar.low_vnd for bar in selected),
        "volume_shares": volume, "average_volume_shares": volume / len(selected),
        "traded_value_vnd": None,
    }
