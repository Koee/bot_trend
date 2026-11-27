"""Synthetic quotes for offline practice. Values are invented, never fetched."""

from datetime import timedelta

from ..history import MARKET_TZ
from ..simulation.mock_series import series_for_sessions
from .monitor import overview_row

FIXTURES = {
    "FPT": (101000, 100000, 12000),
    "HPG": (22000, 22500, 15000),
    "MBB": (18500, 18500, 22000),
    "ACB": (25200, 25000, 13000),
    "SSI": (27500, 28000, 11000),
    "VCB": (81500, 81000, 9000),
}


def mock_quote(symbol, exchange, timestamp):
    values = FIXTURES.get(symbol) if exchange in (None, "HOSE") else None
    if values is None:
        return None
    price, previous, volume = values
    return {"price": price, "previous_close": previous, "volume": volume, "timestamp": timestamp}


def quote_from_series(item, timestamp):
    days = [day for day, (_, close) in sorted(item.sessions.items()) if close <= timestamp]
    if len(days) < 2 or not all(day in item.bars for day in days[-2:]):
        return None
    previous, latest = (item.bars[day] for day in days[-2:])
    return {"price": latest.close_vnd, "previous_close": previous.close_vnd,
            "volume": latest.volume_shares, "timestamp": latest.closed_at,
            "dataset_id": item.dataset_id}


def d1_provider(entries, sessions):
    items = series_for_sessions(
        [{"symbol": entry.symbol, "exchange": entry.exchange} for entry in entries if entry.enabled], sessions,
    )
    by_key = {(item.symbol, item.exchange): item for item in items}

    def get(symbol, exchange, timestamp):
        item = by_key.get((symbol, exchange))
        if item is not None:
            return quote_from_series(item, timestamp)
        return None

    return get


def mock_overview(entries, timestamp, sessions=None) -> list[dict]:
    coverage = sessions and min(sessions) <= timestamp.astimezone(MARKET_TZ).date() <= max(sessions)
    get = d1_provider(entries, sessions) if coverage else None
    rows = []
    for entry in entries:
        if not entry.enabled:
            continue
        # Exchange-less legacy fixtures are retained for unstructured Watchlists only.
        quote = mock_quote(entry.symbol, None, timestamp) if entry.exchange is None else (
            get(entry.symbol, entry.exchange, timestamp) if get else None
        )
        max_age = timestamp - quote["timestamp"] if quote else timedelta()
        rows.append(overview_row(entry, quote, now=timestamp, mock=True, max_age=max_age))
    return rows
