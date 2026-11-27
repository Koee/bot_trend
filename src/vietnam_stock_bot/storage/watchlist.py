"""Manage watchlist membership without modifying the YAML seed."""

import re
import sqlite3
from contextlib import closing

from ..settings import EXCHANGES, Settings, WatchEntry
from .database import SCHEMA, connect, managed_watchlist, sync_seed_watchlist

def list_watchlist(settings: Settings) -> tuple[str, list[WatchEntry]]:
    if settings.database.exists():
        uri = settings.database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("BEGIN")
            if managed_watchlist(connection):
                columns = {row[1] for row in connection.execute("PRAGMA table_info(watchlist)")}
                priority = "w.priority" if "priority" in columns else "'normal'"
                rows = connection.execute(
                    f"""
                    SELECT s.ticker, s.exchange, w.group_name, w.enabled, {priority}
                    FROM watchlist w JOIN symbols s ON s.id = w.symbol_id
                    ORDER BY w.group_name, s.ticker, s.exchange
                    """
                )
                return "sqlite", [
                    WatchEntry(symbol, exchange or None, group, bool(enabled), priority)
                    for symbol, exchange, group, enabled, priority in rows
                ]
    if settings.watchlist_entries is not None:
        return "yaml", list(settings.watchlist_entries)
    return "yaml", [
        WatchEntry(symbol, None, group, True)
        for group, symbols in sorted(settings.watchlist.items()) for symbol in sorted(symbols)
    ]


def _enable_management(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(watchlist)")}
    if "enabled" not in columns:
        connection.execute(
            "ALTER TABLE watchlist ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))"
        )
    if "priority" not in columns:
        connection.execute(
            "ALTER TABLE watchlist ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal' "
            "CHECK (priority IN ('high', 'normal', 'low'))"
        )
    connection.execute("INSERT OR IGNORE INTO watchlist_management VALUES (1)")


def sync_watchlist(settings: Settings) -> int:
    """Apply the structured seed atomically and retain non-priority memberships disabled."""
    if settings.watchlist_entries is None:
        raise ValueError("Watchlist sync requires the structured YAML list")
    with closing(connect(settings.database)) as connection, connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        _enable_management(connection)
        connection.execute("UPDATE watchlist SET enabled=0")
        for entry in settings.watchlist_entries:
            connection.execute(
                "INSERT INTO symbols(ticker, exchange) VALUES (?, ?) ON CONFLICT(ticker, exchange) DO NOTHING",
                (entry.symbol, entry.exchange),
            )
            connection.execute(
                "DELETE FROM watchlist WHERE symbol_id IN ("
                "SELECT id FROM symbols WHERE ticker=? AND exchange IN ('', ?))",
                (entry.symbol, entry.exchange),
            )
            connection.execute(
                "INSERT INTO watchlist(group_name, symbol_id, enabled, priority) "
                "SELECT ?, id, ?, ? FROM symbols WHERE ticker=? AND exchange=?",
                (entry.group, entry.enabled, entry.priority, entry.symbol, entry.exchange),
            )
    return len(settings.watchlist_entries)


def change_watchlist(
    settings: Settings, action: str, symbol: str, exchange: str | None, group: str | None,
) -> None:
    symbol = symbol.strip().upper()
    exchange = exchange.strip().upper() if exchange is not None else ""
    if not re.fullmatch(r"[A-Z][A-Z0-9]{2}", symbol):
        raise ValueError("Stock symbol must have three letters/digits and start with a letter")
    if (exchange or action == "add") and exchange not in EXCHANGES:
        raise ValueError("Exchange must be HOSE, HNX or UPCOM")
    if action in {"add", "move"} and (not group or not re.fullmatch(r"[a-z][a-z0-9_]*", group)):
        raise ValueError("Group must start with a lowercase letter and use lowercase letters, digits or underscores")

    with closing(connect(settings.database)) as connection, connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        if not managed_watchlist(connection):
            if settings.watchlist_entries is not None:
                raise ValueError("Run watchlist sync before editing the structured watchlist")
            sync_seed_watchlist(connection, settings.watchlist)
        _enable_management(connection)

        existing = connection.execute(
            """
            SELECT s.id, s.exchange FROM symbols s
            WHERE s.ticker = ? AND EXISTS (SELECT 1 FROM watchlist w WHERE w.symbol_id = s.id)
            """, (symbol,),
        ).fetchall()
        ids = {market: symbol_id for symbol_id, market in existing}
        if action == "add":
            if exchange in ids:
                raise ValueError("Symbol and exchange already in watchlist")
            connection.execute(
                "INSERT INTO symbols(ticker, exchange) VALUES (?, ?) ON CONFLICT(ticker, exchange) DO NOTHING",
                (symbol, exchange),
            )
            # Adding an exchange resolves the exchange-less seed entry.
            if "" in ids:
                connection.execute("DELETE FROM watchlist WHERE symbol_id = ?", (ids[""],))
            connection.execute(
                "INSERT INTO watchlist(group_name, symbol_id) "
                "SELECT ?, id FROM symbols WHERE ticker = ? AND exchange = ?",
                (group, symbol, exchange),
            )
            return

        if exchange:
            symbol_id = ids.get(exchange)
        elif len(existing) > 1:
            raise ValueError("Symbol has multiple exchanges; specify --exchange")
        else:
            symbol_id = existing[0][0] if existing else None
        if symbol_id is None:
            raise ValueError("Symbol and exchange not found in watchlist")
        if action == "remove":
            connection.execute("DELETE FROM watchlist WHERE symbol_id = ?", (symbol_id,))
        elif action in {"enable", "disable"}:
            connection.execute("UPDATE watchlist SET enabled = ? WHERE symbol_id = ?", (action == "enable", symbol_id))
        elif action == "move":
            enabled, priority = connection.execute(
                "SELECT enabled, priority FROM watchlist WHERE symbol_id = ? ORDER BY group_name LIMIT 1",
                (symbol_id,),
            ).fetchone()
            connection.execute("DELETE FROM watchlist WHERE symbol_id = ?", (symbol_id,))
            connection.execute(
                "INSERT INTO watchlist(group_name, symbol_id, enabled, priority) VALUES (?, ?, ?, ?)",
                (group, symbol_id, enabled, priority),
            )
        else:
            raise ValueError("Unsupported watchlist action")
