"""Build overview rows and classify quote health without storage or network I/O."""

from datetime import datetime, timedelta
from enum import StrEnum

from ..storage.watchlist import WatchEntry


class DataStatus(StrEnum):
    MOCK = "MOCK"
    NO_DATA = "NO_DATA"
    STALE = "STALE"
    INVALID = "INVALID"
    INCOMPLETE = "INCOMPLETE"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    CONTRACT_BLOCKED = "CONTRACT_BLOCKED"
    VALID = "VALID"


def overview_row(
    entry: WatchEntry, quote: dict | None, *, now: datetime, mock: bool,
    provider_available: bool = True, contract_ready: bool = True,
    max_age: timedelta = timedelta(minutes=15),
) -> dict:
    row = {
        "symbol": entry.symbol, "exchange": entry.exchange, "group": entry.group,
        "company_name": None, "latest_price_vnd": None, "previous_close_vnd": None,
        "change_vnd": None, "change_percent": None, "volume_shares": None,
        "last_update": None, "provider": "MOCK" if mock else "DNSE",
        "data_mode": "MOCK" if mock else "OFFLINE",
    }
    if not contract_ready and not mock:
        status = DataStatus.CONTRACT_BLOCKED
    elif not provider_available:
        status = DataStatus.PROVIDER_UNAVAILABLE
    elif quote is None:
        status = DataStatus.NO_DATA
    elif not isinstance(quote, dict) or not _valid_quote(quote, now):
        status = DataStatus.INVALID
    else:
        price, previous, volume = (quote[key] for key in ("price", "previous_close", "volume"))
        stamp = quote["timestamp"]
        status = DataStatus.MOCK if mock else DataStatus.VALID
        if now - stamp > max_age:
            status = DataStatus.STALE
        row.update(
            data_mode="MOCK" if mock else "LIVE",
            latest_price_vnd=price, previous_close_vnd=previous, change_vnd=price - previous,
            change_percent=round((price - previous) * 100 / previous, 4),
            volume_shares=volume, last_update=stamp.isoformat(),
        )
        if mock and quote.get("dataset_id"):
            row.update(dataset_id=quote["dataset_id"], timeframe="D1")
    return row | {"data_status": status}


def _valid_quote(quote: dict, now: datetime) -> bool:
    price, previous, volume = (quote.get(key) for key in ("price", "previous_close", "volume"))
    stamp = quote.get("timestamp")
    return (
        all(type(value) is int and 0 < value < 2**63 for value in (price, previous))
        and type(volume) is int and 0 <= volume < 2**63
        and isinstance(stamp, datetime) and stamp.utcoffset() is not None and stamp <= now
    )
