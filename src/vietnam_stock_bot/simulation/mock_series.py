"""Build isolated synthetic scenarios without using another venue's calendar."""

from datetime import date
from hashlib import sha256

from ..history import DailyBar, MARKET_TZ
from ..providers.dnse_data import load_sessions
from ..storage.watchlist import list_watchlist
from .replay import MockSeries

REVISION = "mock-d1-v2"


def universe(settings, symbol: str | None):
    source, entries = list_watchlist(settings)
    chosen = [entry for entry in entries if entry.enabled and (symbol is None or symbol == entry.symbol)]
    if symbol is not None and not chosen:
        raise ValueError("Symbol is not enabled in the Watchlist")
    return source, [
        {"symbol": entry.symbol, "exchange": entry.exchange} for entry in chosen
    ]


def make_series(instruments, hose_calendar, as_of):
    eligible = [entry for entry in instruments if entry["exchange"] == "HOSE"]
    excluded = [
        entry | {"status": "NO_DATA", "reason": "VENUE_CALENDAR_NOT_VERIFIED"}
        for entry in instruments if entry["exchange"] != "HOSE"
    ]
    if not eligible:
        return [], excluded
    sessions = load_sessions(hose_calendar)
    day = as_of.astimezone(MARKET_TZ).date()
    if not min(sessions) <= day <= max(sessions):
        raise ValueError("CALENDAR_OUT_OF_RANGE")
    return series_for_sessions(eligible, sessions), excluded


def series_for_sessions(instruments, sessions):
    calendar_id = sha256("|".join(
        f"{day.isoformat()}:{opening.isoformat()}:{closing.isoformat()}"
        for day, (opening, closing) in sorted(sessions.items())
    ).encode()).hexdigest()[:8]
    return [
        MockSeries(entry["symbol"], "HOSE", sessions, _fixture(sessions, entry["symbol"]),
                   dataset_id=f"{REVISION}:HOSE:{entry['symbol']}:D1:{calendar_id}")
        for entry in instruments if entry["exchange"] == "HOSE"
    ]


def _fixture(sessions, symbol: str) -> dict[date, DailyBar]:
    # FPT remains the reference scenario used in simulator regression tests.
    # Other instruments derive separate price, volume and event patterns from their identity.
    seed = int.from_bytes(sha256(f"HOSE:{symbol}:D1".encode()).digest()[:8], "big")
    reference = symbol == "FPT"
    basis = 25_000 + sum(map(ord, symbol)) * 20 if reference else 32_000 + seed % 22_000
    slope = 70 if reference else (-45, 0, 52, 83)[seed % 4]
    shift = 0 if reference else 1 + seed % 21
    normal_volume = 10_000 if reference else 7_500 + seed % 26_000
    bars = {}
    for number, (day, (opening, closing)) in enumerate(sorted(sessions.items())):
        phase = (number + shift) % 25
        wave = 0 if reference else ((number * (3 + seed % 5) + shift) % 17 - 8) * (16 + seed % 13)
        base = max(5_000, basis + slope * number) + wave
        open_vnd = close = base
        volume = normal_volume if reference else normal_volume + ((number + shift) % 11) * 380
        if phase == 20:
            close += 1_300 if reference else 950 + seed % 900
            volume = 24_000 if reference else volume * 2
        elif phase == 24:
            close -= 2_400 if reference else 900 + seed % 1_500
            volume = 24_000 if reference else volume * 2
        elif phase == 0 and number and (number // 25) % 2 == 0:
            open_vnd -= 1_500
        bars[day] = DailyBar(
            day, opening, closing, open_vnd, max(open_vnd, close) + 50,
            min(open_vnd, close) - 50, close, volume,
        )
    return bars
