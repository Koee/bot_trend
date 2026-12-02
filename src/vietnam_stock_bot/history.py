"""Provider-neutral historical daily bar ingestion."""

import sqlite3
from dataclasses import dataclass
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Protocol
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass(frozen=True)
class DailyBar:
    session_date: date
    opened_at: datetime
    closed_at: datetime
    open_vnd: int
    high_vnd: int
    low_vnd: int
    close_vnd: int
    volume_shares: int

    def validate(self, start: date, end: date, received_at: datetime) -> None:
        if not start <= self.session_date <= end:
            raise ValueError("Session date outside the requested range")
        for timestamp in (self.opened_at, self.closed_at):
            if timestamp.utcoffset() is None:
                raise ValueError("Bar timestamps must include a UTC offset")
            if timestamp.astimezone(MARKET_TZ).date() != self.session_date:
                raise ValueError("Bar timestamp does not match the market session")
        if not self.opened_at < self.closed_at <= received_at:
            raise ValueError("Bar timestamps do not describe a closed session")
        prices = (self.open_vnd, self.high_vnd, self.low_vnd, self.close_vnd)
        if any(type(price) is not int or price <= 0 for price in prices):
            raise ValueError("Prices must be positive integer VND amounts")
        if not self.low_vnd <= min(self.open_vnd, self.close_vnd) <= max(
            self.open_vnd, self.close_vnd
        ) <= self.high_vnd:
            raise ValueError("Inconsistent OHLC prices")
        if type(self.volume_shares) is not int or self.volume_shares < 0:
            raise ValueError("Volume must be a nonnegative integer share count")


class DailyHistoryProvider(Protocol):
    name: str

    # Return normalized VND prices, share counts, and offset-aware timestamps.
    def daily_bars(
        self, symbol: str, exchange: str, start: date, end: date
    ) -> Iterable[DailyBar]: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS source_daily_bars (
    source TEXT NOT NULL,
    exchange TEXT NOT NULL,
    symbol TEXT NOT NULL,
    price_basis TEXT NOT NULL,
    session_date TEXT NOT NULL,
    opened_at_utc TEXT NOT NULL,
    closed_at_utc TEXT NOT NULL,
    open_vnd INTEGER NOT NULL,
    high_vnd INTEGER NOT NULL,
    low_vnd INTEGER NOT NULL,
    close_vnd INTEGER NOT NULL,
    volume_shares INTEGER NOT NULL,
    received_at_utc TEXT NOT NULL,
    revision INTEGER NOT NULL,
    PRIMARY KEY (source, exchange, symbol, price_basis, session_date, revision)
)
"""

LATEST = """
SELECT opened_at_utc, closed_at_utc, open_vnd, high_vnd, low_vnd, close_vnd,
       volume_shares, revision
FROM source_daily_bars
WHERE source = ? AND exchange = ? AND symbol = ? AND price_basis = ?
  AND session_date = ?
ORDER BY revision DESC LIMIT 1
"""


@dataclass(frozen=True)
class IngestionResult:
    received: int
    inserted: int
    revised: int
    unchanged: int
    missing_sessions: tuple[date, ...]


def ingest_daily_history(
    database: Path,
    provider: DailyHistoryProvider,
    *,
    symbol: str,
    exchange: str,
    start: date,
    end: date,
    price_basis: str,
    expected_sessions: set[date] | None = None,
    import_manifest: tuple[str, dict] | None = None,
) -> IngestionResult:
    if start > end:
        raise ValueError("Start date must be on or before end date")
    if price_basis not in {"adjusted", "unadjusted"}:
        raise ValueError("Specify adjusted or unadjusted prices")
    symbol, exchange = symbol.strip().upper(), exchange.strip().upper()
    source = provider.name.strip()
    if not all((symbol, exchange, source)):
        raise ValueError("Source, symbol, and exchange are required")
    if expected_sessions is not None and any(
        not start <= session <= end for session in expected_sessions
    ):
        raise ValueError("Expected sessions must lie within the requested range")

    bars = list(provider.daily_bars(symbol, exchange, start, end))
    received_at = datetime.now(timezone.utc)
    seen = set()
    for bar in bars:
        bar.validate(start, end, received_at)
        if bar.session_date in seen:
            raise ValueError(f"Duplicate session: {bar.session_date}")
        if expected_sessions is not None and bar.session_date not in expected_sessions:
            raise ValueError(f"Unexpected trading session: {bar.session_date}")
        seen.add(bar.session_date)

    missing = tuple(sorted((expected_sessions or set()) - seen))
    if import_manifest is not None and (missing or not bars):
        raise ValueError("CSV_HISTORY_INCOMPLETE: " + ", ".join(day.isoformat() for day in missing))

    inserted = revised = unchanged = 0
    connection = sqlite3.connect(database)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(SCHEMA)
            if import_manifest is not None:
                digest, manifest = import_manifest
                connection.execute("""CREATE TABLE IF NOT EXISTS history_csv_imports (
                    digest TEXT PRIMARY KEY, manifest TEXT NOT NULL, imported_at_utc TEXT NOT NULL
                ) STRICT""")
                connection.execute("INSERT OR IGNORE INTO history_csv_imports VALUES (?, ?, ?)",
                                   (digest, json.dumps(manifest, ensure_ascii=False), received_at.isoformat()))
            for bar in bars:
                key = (source, exchange, symbol, price_basis, bar.session_date.isoformat())
                values = (
                    bar.opened_at.astimezone(timezone.utc).isoformat(),
                    bar.closed_at.astimezone(timezone.utc).isoformat(),
                    bar.open_vnd,
                    bar.high_vnd,
                    bar.low_vnd,
                    bar.close_vnd,
                    bar.volume_shares,
                )
                previous = connection.execute(LATEST, key).fetchone()
                if previous is not None and previous[:-1] == values:
                    unchanged += 1
                    continue
                revision = 1 if previous is None else previous[-1] + 1
                connection.execute(
                    "INSERT INTO source_daily_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*key, *values, received_at.isoformat(), revision),
                )
                if previous is None:
                    inserted += 1
                else:
                    revised += 1
    finally:
        connection.close()

    return IngestionResult(len(bars), inserted, revised, unchanged, missing)
