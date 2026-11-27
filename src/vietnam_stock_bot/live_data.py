"""Read approved DNSE candles without API requests or MOCK fallback."""

from datetime import datetime, timezone
from hashlib import sha256

from .analysis.daily import analyze_mock_d1
from .dnse_update import venue_sessions
from .history import DailyBar, MARKET_TZ
from .providers.dnse_client import DnseError
from .providers.dnse_data import storage_contract as load_contract
from .storage.database import read_dnse_daily


def has_permission(contract, function, mode="buffered_window"):
    profile = contract.get("buffered_window", {}) if mode == "buffered_window" else contract
    reference = profile.get(f"{function}_provider_reference")
    return isinstance(reference, str) and bool(reference.strip())


def live_stock(settings, contract_path, symbol, exchange, as_of, days, *, dashboard=False):
    result = dict(symbol=symbol, exchange=exchange, timeframe="D1", source="DNSE", mode="LIVE",
                  as_of=as_of.isoformat(), history_sessions_used=0, latest_signal=None, latest=None,
                  latest_closed_session=None, dataset_id=None, price_basis=None, retrieved_at=None,
                  points=[], window_summary=None, freshness="NO_DATA")
    if symbol not in {"FPT", "HPG"} or exchange != "HOSE":
        return result | {"status": "CONTRACT_BLOCKED", "reason": "INSTRUMENT_SCOPE_UNCONFIRMED"}
    mode = "buffered_window" if symbol == "FPT" else "strict"
    try:
        contract = load_contract(contract_path, mode=mode, scope=f"{symbol}/{exchange}/D1")
    except (DnseError, OSError, ValueError, TypeError, AttributeError):
        return result | {"status": "CONTRACT_BLOCKED", "reason": "STORAGE_OR_PRICE_BASIS_UNCONFIRMED"}
    references = ["in_memory_analysis"]
    if dashboard:
        references.append("local_dashboard")
    if not all(has_permission(contract, key, mode) for key in references):
        return result | {"status": "CONTRACT_BLOCKED", "reason": "FUNCTION_PERMISSION_UNCONFIRMED"}
    basis = contract["price_basis"]
    result["price_basis"] = basis
    try:
        sessions = venue_sessions(contract_path.parent, exchange)
    except (DnseError, OSError, ValueError):
        return result | {"status": "NO_DATA", "reason": "VENUE_CALENDAR_NOT_VERIFIED"}
    rows = read_dnse_daily(settings.database, symbol, exchange) if settings.database.exists() else []
    bars, timestamps, identifiers = [], {}, {}
    for row in rows:
        if row["price_basis"] != basis:
            continue
        retrieved = datetime.fromtimestamp(row["received_at_utc"], timezone.utc)
        if retrieved > as_of:
            continue
        opening = datetime.fromtimestamp(row["opened_at_utc"], timezone.utc)
        closing = datetime.fromtimestamp(row["closed_at_utc"], timezone.utc)
        day = opening.astimezone(MARKET_TZ).date()
        if not opening < closing <= retrieved or day in timestamps:
            return result | {"status": "INVALID", "reason": "INVALID_STORED_SESSION"}
        timestamps[day] = retrieved
        identifiers[day] = (opening.isoformat(), closing.isoformat(), *(row[key] for key in (
            "open_vnd", "high_vnd", "low_vnd", "close_vnd", "volume_shares")))
        bars.append(DailyBar(day, opening, closing, *identifiers[day][2:]))

    def analyze(at):
        return analyze_mock_d1(bars, sessions, symbol=symbol, exchange=exchange, as_of=at,
                               window_days=days, history_lookback_sessions=settings.history_lookback_sessions,
                               source="DNSE")

    analysis = analyze(as_of)
    freshness = analysis["status"] if analysis["status"] in {"NO_DATA", "STALE", "INVALID", "INCOMPLETE"} else "VALID"
    if freshness == "STALE" and timestamps:
        last = max(timestamps)
        if last in sessions:
            previous = analyze(sessions[last][1])
            analysis["latest"] = previous.get("latest")
            analysis["points"] = [point | {"signal": None} for point in previous.get("points", [])
                                  if point["bar"]["session_date"].isoformat() >= analysis["window_start"]]
    if freshness != "VALID":
        analysis["latest_signal"] = None
    latest = analysis.get("latest")
    if latest:
        last = latest["bar"]["session_date"]
        result["retrieved_at"] = timestamps[last].isoformat()
        result["latest_available_session"] = last.isoformat()
        keys = sorted(day for day in identifiers if day <= last)[-settings.history_lookback_sessions:]
        digest = sha256(repr([identifiers[day] for day in keys]).encode()).hexdigest()[:16]
        result["dataset_id"] = f"DNSE:{exchange}:{symbol}:D1:{basis}:{digest}"
    return result | analysis | {"freshness": freshness}
