"""Dedicated SQLite storage for MOCK snapshots. No market database writes."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ..storage.database import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS backtest_latest (
    id INTEGER PRIMARY KEY CHECK(id=1), report TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS paper_accounts (
    name TEXT PRIMARY KEY, configuration TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS paper_runs (
    account TEXT NOT NULL REFERENCES paper_accounts(name),
    as_of TEXT NOT NULL, report TEXT NOT NULL,
    PRIMARY KEY(account, as_of)
) STRICT;
CREATE TABLE IF NOT EXISTS paper_orders (
    account TEXT NOT NULL REFERENCES paper_accounts(name),
    order_id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(account, order_id)
) STRICT;
CREATE TABLE IF NOT EXISTS paper_executions (
    account TEXT NOT NULL, order_id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(account, order_id),
    FOREIGN KEY(account, order_id) REFERENCES paper_orders(account, order_id)
) STRICT;
"""


def _write(path):
    database = connect(path)
    try:
        database.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
    except sqlite3.Error:
        database.close()
        raise
    return database


def _read(path):
    if not path.exists():
        raise ValueError("No simulation database found")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def save_backtest(path: Path, report: dict):
    _require_mock(report)
    with closing(_write(path)) as db, db:
        db.execute("INSERT OR REPLACE INTO backtest_latest VALUES (1, ?)", (json.dumps(report),))


def read_backtest(path: Path) -> dict:
    with closing(_read(path)) as db:
        row = db.execute("SELECT report FROM backtest_latest WHERE id=1").fetchone()
    if row is None:
        raise ValueError("No backtest report found")
    return json.loads(row[0])


def create_account(path: Path, name: str, configuration: dict):
    with closing(_write(path)) as db, db:
        if db.execute("SELECT 1 FROM paper_accounts WHERE name=?", (name,)).fetchone():
            raise ValueError("Paper account already exists")
        db.execute("INSERT INTO paper_accounts VALUES (?, ?)", (name, json.dumps(configuration)))


def read_account(path: Path, name: str):
    with closing(_read(path)) as db:
        row = db.execute("SELECT configuration FROM paper_accounts WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError("Paper account not found")
        last = db.execute(
            "SELECT as_of, report FROM paper_runs WHERE account=? ORDER BY as_of DESC LIMIT 1", (name,),
        ).fetchone()
        return json.loads(row[0]), (last[0], json.loads(last[1])) if last else None


def save_paper(path: Path, account: str, as_of: str, report: dict) -> tuple[dict, bool]:
    _require_mock(report)
    # Canonicalize tuples from dataclass serialization before comparing persisted prefixes.
    serialized = json.dumps(report)
    canonical = json.loads(serialized)
    with closing(_write(path)) as db, db:
        last = db.execute(
            "SELECT as_of, report FROM paper_runs WHERE account=? ORDER BY as_of DESC LIMIT 1", (account,),
        ).fetchone()
        if last:
            if as_of == last[0]:
                return json.loads(last[1]), False
            if as_of < last[0]:
                raise ValueError("Paper replay cannot move backwards")
            prior = json.loads(last[1])
            for key in ("instruments", "orders", "executions", "signal_events", "chart_points", "equity_curve"):
                if canonical[key][:len(prior[key])] != prior[key]:
                    raise ValueError("Paper fixture or historical replay changed; use another account")
        db.executemany(
            "INSERT OR IGNORE INTO paper_orders VALUES (?,?,?)",
            ((account, row["order_id"], json.dumps(row)) for row in canonical["orders"]),
        )
        db.executemany(
            "INSERT OR IGNORE INTO paper_executions VALUES (?,?,?)",
            ((account, row["order_id"], json.dumps(row)) for row in canonical["executions"]),
        )
        db.execute("INSERT INTO paper_runs VALUES (?, ?, ?)", (account, as_of, serialized))
    return canonical, True


def _require_mock(report):
    if report.get("source") != "MOCK":
        raise ValueError("Simulation storage only accepts MOCK reports")
