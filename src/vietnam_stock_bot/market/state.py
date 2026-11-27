"""Local monitoring run journal, snapshots, and durable notification events."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from ..storage.database import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_runs (
    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, action TEXT NOT NULL,
    mode TEXT NOT NULL, status TEXT NOT NULL, detail TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS monitor_snapshots (
    session TEXT NOT NULL, mode TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(session, mode)
) STRICT;
CREATE TABLE IF NOT EXISTS monitor_health (
    topic TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS monitor_outbox (
    event_key TEXT PRIMARY KEY, kind TEXT NOT NULL, source TEXT NOT NULL,
    observed_at TEXT NOT NULL, data_status TEXT NOT NULL, content TEXT NOT NULL,
    delivery TEXT NOT NULL DEFAULT 'pending'
) STRICT;
"""


class CycleBusy(RuntimeError):
    pass


@contextmanager
def cycle_lock(path: Path):
    with closing(sqlite3.connect(path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise CycleBusy("CYCLE_BUSY") from None
            raise
        try:
            yield
        finally:
            lock.rollback()


def open_state(path: Path):
    database = connect(path)
    try:
        database.executescript(SCHEMA)
    except sqlite3.Error:
        database.close()
        raise
    return database


def queue(database, key, notice):
    database.execute(
        """
        INSERT OR IGNORE INTO monitor_outbox
          (event_key, kind, source, observed_at, data_status, content)
        VALUES (?,?,?,?,?,?)
        """,
        (key, notice.kind, notice.source, notice.observed_at.isoformat(),
         notice.data_status, notice.content),
    )


def transition(database, topic, fault, now, source, detail, notice_type):
    from ..notifications.formatter import Notice

    prior = database.execute("SELECT fingerprint FROM monitor_health WHERE topic=?", (topic,)).fetchone()
    old = prior[0] if prior else ""
    if old == fault:
        return "ongoing" if fault else "healthy"
    database.execute(
        """
        INSERT INTO monitor_health VALUES (?,?)
        ON CONFLICT(topic) DO UPDATE SET fingerprint=excluded.fingerprint
        """, (topic, fault),
    )
    status = "NEW_ERROR" if fault else "RECOVERED"
    label = "Phát sinh lỗi" if fault else "Phục hồi"
    queue(database, uuid4().hex, Notice(
        notice_type, source, now, status, f"{label} — {detail}",
    ))
    return status.lower()


def store_snapshot(database, snapshot):
    database.execute(
        """
        INSERT INTO monitor_snapshots VALUES (?,?,?)
        ON CONFLICT(session,mode) DO UPDATE SET payload=excluded.payload
        """, (snapshot["session"], snapshot["mode"], json.dumps(snapshot)),
    )


def read_snapshot(database, session, mode):
    if database is None or not has_table(database, "monitor_snapshots"):
        return None
    row = database.execute(
        "SELECT payload FROM monitor_snapshots WHERE session=? AND mode=?", (session, mode),
    ).fetchone()
    return json.loads(row[0]) if row else None


def has_table(database, name):
    return bool(database.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone())


@contextmanager
def read_state(path):
    if not path.exists():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        database.row_factory = sqlite3.Row
        database.execute("BEGIN")
        yield database


def status(path):
    with read_state(path) as database:
        if database is None or not has_table(database, "monitor_runs"):
            return {"runs": [], "errors": [], "notifications": {}}
        return {
            "runs": [dict(row) for row in database.execute("SELECT * FROM monitor_runs ORDER BY id DESC LIMIT 10")],
            "errors": [dict(row) for row in database.execute(
                "SELECT * FROM monitor_runs WHERE status IN ('error','degraded') ORDER BY id DESC LIMIT 10",
            )],
            "notifications": dict(database.execute(
                "SELECT delivery, count(*) FROM monitor_outbox GROUP BY delivery",
            )),
        }
