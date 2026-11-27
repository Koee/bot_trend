"""Plan bounded FPT D1 updates from the local DNSE store and venue calendars."""

from datetime import datetime, timezone

from .history import DailyBar, MARKET_TZ
from .market.time_window import reporting_dates
from .providers.dnse_client import DnseError
from .providers.dnse_data import import_bounds, load_sessions, normalize_rows
from .storage.database import read_dnse_daily, save_dnse_daily

MAX_SESSIONS_PER_REQUEST = 10


def venue_sessions(folder, exchange):
    prefix = exchange.lower()
    files = sorted(folder.glob(f"{prefix}-sessions-[0-9][0-9][0-9][0-9].csv"))
    legacy = folder / "hose-sessions.csv"
    if exchange == "HOSE" and legacy.is_file() and not any(path.stem.endswith("-2026") for path in files):
        files.append(legacy)
    if not files:
        raise DnseError(f"VENUE_CALENDAR_NOT_VERIFIED: {exchange}")
    sessions = {}
    years = set()
    for path in files:
        year = 2026 if path == legacy else int(path.stem.rsplit("-", 1)[1])
        current = load_sessions(path)
        if year in years or any(day.year != year or day in sessions for day in current):
            raise DnseError("Invalid or duplicate venue calendar year")
        years.add(year)
        sessions.update(current)
    if years != set(range(min(years), max(years) + 1)):
        raise DnseError("Venue calendar contains a missing year")
    return dict(sorted(sessions.items()))


def plan_update(sessions, rows, *, basis, now, target, report_days, audit=0):
    start, end = reporting_dates(now, report_days)
    if not min(sessions) <= end <= max(sessions):
        raise DnseError("CALENDAR_OUT_OF_RANGE")
    closed = sorted(day for day, (_, closing) in sessions.items() if closing <= now)
    expected = closed[-target:]
    if not expected:
        raise DnseError("NO_CLOSED_SESSION")
    if basis is None and len({row["price_basis"] for row in rows}) > 1:
        raise DnseError("MULTIPLE_PRICE_BASES: select an approved price basis before evaluating coverage")
    available = set()
    for row in rows:
        if basis is not None and row["price_basis"] != basis:
            continue
        opening = datetime.fromtimestamp(row["opened_at_utc"], timezone.utc)
        closing = datetime.fromtimestamp(row["closed_at_utc"], timezone.utc)
        day = opening.astimezone(MARKET_TZ).date()
        if day < expected[0] or day > end:
            continue
        if day in available or sessions.get(day) != (opening, closing) or closing > now:
            raise DnseError("INVALID_STORED_SESSION: check duplicate, future candle or calendar change")
        bar = DailyBar(day, opening, closing, row["open_vnd"], row["high_vnd"], row["low_vnd"],
                       row["close_vnd"], row["volume_shares"])
        bar.validate(day, day, now)
        available.add(day)

    missing = [day for day in expected if day not in available]
    coverage = ("NO_DATA" if not available else "STALE" if expected[-1] not in available
                else "INCOMPLETE" if missing else "INSUFFICIENT_DATA" if len(expected) < target else "VALID")
    if audit:
        window = expected[-audit:]
        if any(day not in available for day in window):
            raise DnseError("Audit needs every selected session already stored")
        batches = [window]
    else:
        remaining = set(missing)
        batches = []
        index = len(expected) - 1
        while remaining:
            while expected[index] not in remaining:
                index -= 1
            right = index
            # Reserve one spot for a stored neighbor so a revision aborts the entire batch.
            left = right
            while left > 0 and expected[left - 1] in remaining and right - left < MAX_SESSIONS_PER_REQUEST - 2:
                left -= 1
            days = expected[left:right + 1]
            remaining.difference_update(days)
            if right + 1 < len(expected) and expected[right + 1] in available:
                days = [*days, expected[right + 1]]
            elif left > 0 and expected[left - 1] in available:
                days = [expected[left - 1], *days]
            batches.append(days)
            index = left - 1

    return {
        "report_start": start, "report_end": end, "latest_closed": expected[-1],
        "latest_stored": max(available, default=None), "target_sessions": target,
        "calendar_sessions": len(expected), "stored_sessions": len(available),
        "missing_sessions": missing, "coverage": coverage, "batches": batches,
    }


def get_plan(settings, sessions, *, symbol, exchange, basis, now, audit=0):
    rows = read_dnse_daily(settings.database, symbol, exchange) if settings.database.exists() else []
    return plan_update(sessions, rows, basis=basis, now=now, target=settings.history_lookback_sessions,
                       report_days=settings.analysis_window_days, audit=audit)


def apply_batches(settings, sessions, plan, contract, client, *, symbol, exchange, max_batches, clock,
                  mode="buffered_window"):
    results = []
    for days in plan["batches"][:max_batches]:
        selected = {day: sessions[day] for day in days}
        start, end = import_bounds(selected, contract, mode)
        rows = client.history(symbol, start, end)
        received = clock()
        bars = normalize_rows(rows, selected, contract, received)
        results.append(save_dnse_daily(settings.database, symbol, exchange, contract["price_basis"], bars, received))
    return results
