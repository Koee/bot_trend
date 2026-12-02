"""Import normalized historical bars from a local provider export."""

import argparse
import csv
import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from .history import DailyBar, ingest_daily_history


class LocalExport:
    def __init__(self, path: Path):
        self.document = json.loads(path.read_text(encoding="utf-8-sig"))
        self.name = self.document["source"]
        self.price_basis = self.document["price_basis"]

    def daily_bars(self, symbol: str, exchange: str, start: date, end: date):
        if (self.document["symbol"], self.document["exchange"]) != (symbol, exchange):
            raise ValueError("Export instrument does not match the requested instrument")
        for row in self.document["bars"]:
            session_date = date.fromisoformat(row["session_date"])
            if start <= session_date <= end:
                yield DailyBar(
                    session_date=session_date,
                    opened_at=datetime.fromisoformat(row["opened_at"]),
                    closed_at=datetime.fromisoformat(row["closed_at"]),
                    open_vnd=row["open_vnd"],
                    high_vnd=row["high_vnd"],
                    low_vnd=row["low_vnd"],
                    close_vnd=row["close_vnd"],
                    volume_shares=row["volume_shares"],
                )


def main() -> int:
    if sys.argv[1:2] == ["assistant"]:
        from .notifications.assistant import main as assistant_main

        return assistant_main(sys.argv[2:])
    if sys.argv[1:2] == ["analyst"]:
        from .reports.analyst import main as analyst_main

        return analyst_main(sys.argv[2:])
    if sys.argv[1:2] == ["financial"]:
        from .reports.cli import main as financial_main

        return financial_main(sys.argv[2:])
    if sys.argv[1:2] == ["chart"]:
        from .chart_cli import main as chart_main

        return chart_main(sys.argv[2:])
    if sys.argv[1:2] in (["backtest"], ["paper"]):
        from .simulation_cli import main as simulation_main

        return simulation_main(sys.argv[1], sys.argv[2:])
    if sys.argv[1:2] == ["analysis"]:
        from .analysis_cli import main as analysis_main

        return analysis_main(sys.argv[2:])
    if sys.argv[1:2] == ["telegram"]:
        from .notifications.cli import main as telegram_main

        return telegram_main(sys.argv[2:])
    if sys.argv[1:2] == ["dnse"]:
        from .dnse_cli import main as dnse_main

        return dnse_main(sys.argv[2:])
    if sys.argv[1:2] in (["watchlist"], ["market"]):
        from .monitor_cli import main as monitor_main

        return monitor_main(sys.argv[1], sys.argv[2:])
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Command groups: dnse, watchlist, market, analysis, backtest, paper, chart, telegram, financial (each supports --help)",
    )
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--exchange", required=True)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument(
        "--sessions", type=Path, help="Session-date list for JSON or authoritative session-hours CSV for CSV input"
    )
    parser.add_argument("--metadata", type=Path, help="Required provenance and usage rights JSON for CSV input")
    args = parser.parse_args()
    try:
        if args.input.suffix.lower() == ".csv":
            from .history_csv import stage_csv

            if args.metadata is None or args.sessions is None:
                raise ValueError("CSV input requires --metadata and --sessions")
            result, digest = stage_csv(
                args.db, args.input, args.metadata, args.sessions, symbol=args.symbol, exchange=args.exchange,
                start=args.start, end=args.end,
            )
            print(json.dumps(asdict(result) | {"status": "UNVERIFIED", "manifest": digest}, default=str))
            return 0
        if args.metadata is not None:
            raise ValueError("--metadata is only supported for CSV input")
        provider = LocalExport(args.input)
        sessions = None
        if args.sessions is not None:
            sessions = {
                day
                for line in args.sessions.read_text(encoding="utf-8-sig").splitlines()
                if line.strip() and args.start <= (day := date.fromisoformat(line.strip())) <= args.end
            }
        result = ingest_daily_history(
            args.db,
            provider,
            symbol=args.symbol,
            exchange=args.exchange,
            start=args.start,
            end=args.end,
            price_basis=provider.price_basis,
            expected_sessions=sessions,
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, csv.Error) as error:
        parser.exit(1, f"Import failed: {error}\n")

    summary = asdict(result)
    if sessions is None:
        summary["missing_sessions"] = None
    print(json.dumps(summary, default=str))
    return 2 if result.received == 0 or result.missing_sessions else 0


if __name__ == "__main__":
    raise SystemExit(main())
