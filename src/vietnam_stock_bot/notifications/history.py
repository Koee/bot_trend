"""SQLite notification history and atomic per-event/per-recipient reservations."""

import sqlite3
from contextlib import closing
from pathlib import Path

from ..storage.database import connect

MIN_INTERVAL = 3
PENDING_WINDOW = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS notification_history (
    recipient TEXT NOT NULL,
    event_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'rejected', 'unknown')),
    attempts INTEGER NOT NULL,
    attempted_at REAL NOT NULL,
    retry_at REAL NOT NULL DEFAULT 0,
    error_code TEXT,
    PRIMARY KEY (recipient, event_key)
) STRICT;
"""


def reserve(path: Path, recipient: str, key: str, kind: str, now: float) -> str:
    with closing(connect(path)) as database, database:
        database.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        existing = database.execute(
            "SELECT status FROM notification_history WHERE recipient=? AND event_key=?",
            (recipient, key),
        ).fetchone()
        if existing and existing[0] != "rejected":
            return "duplicate"
        if database.execute(
            """
            SELECT 1 FROM notification_history
            WHERE recipient=? AND (attempted_at>? OR retry_at>?
                OR (status='pending' AND attempted_at>?)) LIMIT 1
            """, (recipient, now - MIN_INTERVAL, now, now - PENDING_WINDOW),
        ).fetchone():
            return "rate_limited"
        database.execute(
            """
            INSERT INTO notification_history
                (recipient,event_key,kind,status,attempts,attempted_at)
            VALUES (?,?,?,'pending',1,?)
            ON CONFLICT(recipient,event_key) DO UPDATE SET
                status='pending', attempts=attempts+1, attempted_at=excluded.attempted_at,
                retry_at=0, error_code=NULL
            """, (recipient, key, kind, now),
        )
        return "reserved"


def finish(path: Path, recipient: str, key: str, status: str, error: str | None, retry_at: float) -> None:
    with closing(connect(path)) as database, database:
        database.execute(
            """
            UPDATE notification_history SET status=?, error_code=?, retry_at=?
            WHERE recipient=? AND event_key=? AND status='pending'
            """, (status, error, retry_at, recipient, key),
        )


def history_summary(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        if not database.execute(
            "SELECT 1 FROM sqlite_master WHERE name='notification_history' AND type='table'"
        ).fetchone():
            return {}
        return dict(database.execute("SELECT status, count(*) FROM notification_history GROUP BY status"))


def accepted_test(path: Path, recipient: str | None = None) -> bool:
    """Check Telegram API acceptance of an explicitly sent test message."""
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        if not database.execute(
            "SELECT 1 FROM sqlite_master WHERE name='notification_history' AND type='table'"
        ).fetchone():
            return False
        return bool(database.execute(
            """
            SELECT 1 FROM notification_history
            WHERE kind='test' AND status='sent' AND (? IS NULL OR recipient=?) LIMIT 1
            """, (recipient, recipient),
        ).fetchone())


def recent_history(path: Path) -> list[dict]:
    """Return a bounded, redacted history for local display."""
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        if not database.execute(
            "SELECT 1 FROM sqlite_master WHERE name='notification_history' AND type='table'"
        ).fetchone():
            return []
        database.row_factory = sqlite3.Row
        return [dict(row) for row in database.execute(
            "SELECT kind, status, attempts, attempted_at FROM notification_history ORDER BY attempted_at DESC LIMIT 20"
        )]
