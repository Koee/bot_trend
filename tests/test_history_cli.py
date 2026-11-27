import json
import os
import sqlite3
import subprocess
import sys
from uuid import uuid4
import unittest
from pathlib import Path


class HistoryCliTests(unittest.TestCase):
    def test_import_retry_revision_missing_session_and_invalid_bar(self):
        root = Path(__file__).resolve().parent / f"history-test-{uuid4().hex}"
        root.mkdir()
        try:

            export = root / "export.json"
            database = root / "history.sqlite"
            sessions = root / "sessions.txt"
            sessions.write_text("2024-01-02\n2024-01-03\n", encoding="utf-8")
            bar = {
                "session_date": "2024-01-02",
                "opened_at": "2024-01-02T09:00:00+07:00",
                "closed_at": "2024-01-02T15:00:00+07:00",
                "open_vnd": 12000,
                "high_vnd": 13000,
                "low_vnd": 11000,
                "close_vnd": 12500,
                "volume_shares": 200,
            }

            def run():
                export.write_text(json.dumps({
                    "source": "test-fixture",
                    "symbol": "TEST",
                    "exchange": "TEST",
                    "price_basis": "unadjusted",
                    "bars": [bar],
                }), encoding="utf-8")
                return subprocess.run(
                    [
                        sys.executable, "-B", "-m", "vietnam_stock_bot.cli",
                        "--input", str(export), "--db", str(database),
                        "--symbol", "TEST", "--exchange", "TEST",
                        "--start", "2024-01-02", "--end", "2024-01-03",
                        "--sessions", str(sessions),
                    ],
                    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
                    capture_output=True, text=True,
                )

            first = run()
            self.assertEqual(first.returncode, 2, first.stderr)
            self.assertEqual(json.loads(first.stdout)["missing_sessions"], ["2024-01-03"])
            self.assertEqual(json.loads(first.stdout)["inserted"], 1)
            self.assertEqual(json.loads(run().stdout)["unchanged"], 1)
            bar["close_vnd"] = 12600
            self.assertEqual(json.loads(run().stdout)["revised"], 1)
            bar["close_vnd"] = 14000
            self.assertEqual(run().returncode, 1)
            connection = sqlite3.connect(database)
            try:
                rows = connection.execute(
                    "SELECT source, closed_at_utc, close_vnd, revision "
                    "FROM source_daily_bars ORDER BY revision"
                ).fetchall()
                self.assertEqual(rows, [
                    ("test-fixture", "2024-01-02T08:00:00+00:00", 12500, 1),
                    ("test-fixture", "2024-01-02T08:00:00+00:00", 12600, 2),
                ])
            finally:
                connection.close()
        finally:
            for file in root.iterdir():
                file.unlink()
            root.rmdir()
