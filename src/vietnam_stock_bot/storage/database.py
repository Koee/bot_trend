"""Initialize the Phase 1 SQLite schema and synchronize the configured watchlist."""

import sqlite3
from contextlib import closing
from pathlib import Path

from ..settings import Settings


class StoredCandleConflict(sqlite3.IntegrityError):
    """A DNSE candle differs from the value previously stored for its key."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY,
    ticker TEXT NOT NULL,
    exchange TEXT NOT NULL DEFAULT '',
    UNIQUE (ticker, exchange)
) STRICT;
CREATE TABLE IF NOT EXISTS watchlist (
    group_name TEXT NOT NULL,
    symbol_id INTEGER NOT NULL REFERENCES symbols(id),
    PRIMARY KEY (group_name, symbol_id)
) STRICT;
CREATE TABLE IF NOT EXISTS watchlist_management (
    id INTEGER PRIMARY KEY CHECK (id = 1)
) STRICT;
CREATE TABLE IF NOT EXISTS data_sources (
    code TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1))
) STRICT;
CREATE TABLE IF NOT EXISTS market_candles (
    symbol_id INTEGER NOT NULL REFERENCES symbols(id),
    provider TEXT NOT NULL REFERENCES data_sources(code),
    timeframe TEXT NOT NULL CHECK (length(timeframe) > 0),
    opened_at_utc INTEGER NOT NULL,
    closed_at_utc INTEGER NOT NULL CHECK (closed_at_utc > opened_at_utc),
    received_at_utc INTEGER NOT NULL CHECK (received_at_utc >= closed_at_utc),
    price_basis TEXT NOT NULL CHECK (price_basis IN ('adjusted', 'unadjusted')),
    open_vnd INTEGER NOT NULL,
    high_vnd INTEGER NOT NULL,
    low_vnd INTEGER NOT NULL CHECK (low_vnd > 0),
    close_vnd INTEGER NOT NULL,
    volume_shares INTEGER NOT NULL CHECK (volume_shares >= 0),
    CHECK (low_vnd <= min(open_vnd, close_vnd)),
    CHECK (max(open_vnd, close_vnd) <= high_vnd),
    PRIMARY KEY (symbol_id, provider, timeframe, opened_at_utc, price_basis)
) STRICT;
"""


def connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def managed_watchlist(connection: sqlite3.Connection) -> bool:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'watchlist_management'"
    ).fetchone()
    return bool(table and connection.execute("SELECT 1 FROM watchlist_management").fetchone())


def sync_seed_watchlist(connection: sqlite3.Connection, groups: dict) -> None:
    connection.execute("DELETE FROM watchlist")
    for group, symbols in groups.items():
        for ticker in symbols:
            connection.execute(
                "INSERT INTO symbols(ticker) VALUES (?) ON CONFLICT(ticker, exchange) DO NOTHING",
                (ticker,),
            )
            connection.execute(
                "INSERT INTO watchlist(group_name, symbol_id) "
                "SELECT ?, id FROM symbols WHERE ticker = ? AND exchange = ''",
                (group, ticker),
            )


def initialize(settings: Settings) -> None:
    with closing(connect(settings.database)) as connection, connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        connection.executemany(
            "INSERT INTO data_sources(code, enabled) VALUES (?, ?) "
            "ON CONFLICT(code) DO UPDATE SET enabled = excluded.enabled",
            settings.providers.items(),
        )
        if not managed_watchlist(connection) and settings.watchlist_entries is None:
            sync_seed_watchlist(connection, settings.watchlist)
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("SQLite integrity check failed")


def save_dnse_daily(database: Path, symbol: str, exchange: str, basis: str, bars, received_at) -> dict:
    """Insert a validated batch and preserve the original stored values."""
    with closing(connect(database)) as connection, connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        connection.execute("INSERT OR IGNORE INTO data_sources(code) VALUES ('dnse')")
        connection.execute(
            "INSERT INTO symbols(ticker, exchange) VALUES (?, ?) ON CONFLICT(ticker, exchange) DO NOTHING",
            (symbol, exchange),
        )
        symbol_id = connection.execute(
            "SELECT id FROM symbols WHERE ticker = ? AND exchange = ?", (symbol, exchange),
        ).fetchone()[0]
        inserted = 0
        for bar in bars:
            key = (symbol_id, int(bar.opened_at.timestamp()), basis)
            values = (
                int(bar.closed_at.timestamp()), bar.open_vnd, bar.high_vnd, bar.low_vnd,
                bar.close_vnd, bar.volume_shares,
            )
            cursor = connection.execute(
                """
                INSERT INTO market_candles (
                    symbol_id, provider, timeframe, opened_at_utc, price_basis, closed_at_utc,
                    open_vnd, high_vnd, low_vnd, close_vnd, volume_shares, received_at_utc
                ) VALUES (?, 'dnse', 'D1', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol_id, provider, timeframe, opened_at_utc, price_basis) DO NOTHING
                """,
                (*key, *values, int(received_at.timestamp())),
            )
            inserted += cursor.rowcount
            saved = connection.execute(
                """
                SELECT closed_at_utc, open_vnd, high_vnd, low_vnd, close_vnd, volume_shares
                FROM market_candles
                WHERE symbol_id = ? AND provider = 'dnse' AND timeframe = 'D1'
                      AND opened_at_utc = ? AND price_basis = ?
                """, key,
            ).fetchone()
            if saved != values:
                raise StoredCandleConflict("DNSE candle conflicts with stored values")
        return {"inserted": inserted, "unchanged": len(bars) - inserted, "readback_verified": len(bars)}


def read_dnse_daily(database: Path, symbol: str, exchange: str) -> list[dict]:
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(
            """
            SELECT c.provider, c.timeframe, c.price_basis, c.opened_at_utc, c.closed_at_utc,
                   c.received_at_utc, c.open_vnd, c.high_vnd, c.low_vnd, c.close_vnd, c.volume_shares
            FROM market_candles c JOIN symbols s ON s.id = c.symbol_id
            WHERE s.ticker = ? AND s.exchange = ? AND c.provider = 'dnse' AND c.timeframe = 'D1'
            ORDER BY c.opened_at_utc, c.price_basis
            """, (symbol, exchange),
        )]
