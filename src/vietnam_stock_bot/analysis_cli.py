"""Run repeatable D1 analysis without using a live provider or database."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .analysis.daily import analyze_mock_d1
from .analysis.mock_data import SCENARIOS, mock_bars
from .chart_cli import stock_report
from .providers.dnse_client import DnseError
from .providers.dnse_data import load_sessions
from .settings import PROJECT_ROOT, load_settings
from .simulation.mock_series import universe
from .storage.watchlist import list_watchlist


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli analysis")
    parser.add_argument("--mock", action="store_true", required=True, help="Use synthetic MOCK D1 data only")
    parser.add_argument("--scenario", choices=SCENARIOS, help="Run one isolated synthetic test scenario")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--watchlist", action="store_true", help="Analyze enabled entries from the shared Watchlist")
    selection.add_argument("--symbol", type=str.upper, help="Analyze one enabled instrument")
    parser.add_argument("--as-of", type=datetime.fromisoformat, help="ISO 8601 date/time with UTC offset")
    parser.add_argument("--days", type=int, choices=(7, 14, 30, 90))
    parser.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.config)
        as_of = args.as_of or datetime.now(timezone.utc)
        if as_of.utcoffset() is None:
            raise ValueError("as_of must include a UTC offset")
        options = {
            "as_of": as_of, "window_days": args.days or settings.analysis_window_days,
            "history_lookback_sessions": settings.history_lookback_sessions,
        }
        if args.watchlist:
            if args.scenario:
                raise ValueError("An isolated test scenario cannot be used for the Watchlist")
            source, entries = list_watchlist(settings)
            result = {
                "mode": "MOCK", "watchlist_source": source,
                "results": [
                    stock_report(settings, args.sessions, as_of, options["window_days"],
                                 {"symbol": entry.symbol, "exchange": entry.exchange})
                    | {"priority": entry.priority, "group": entry.group}
                    for entry in entries if entry.enabled
                ],
            }
        elif args.scenario:
            if args.symbol:
                raise ValueError("An isolated test scenario has no Watchlist identity")
            sessions = load_sessions(args.sessions)
            bars = mock_bars(sessions, as_of, args.scenario, settings.history_lookback_sessions)
            result = analyze_mock_d1(bars, sessions, symbol="FPT", **options)
            result["dataset_id"] = f"scenario-d1:{args.scenario}"
        else:
            _, instruments = universe(settings, args.symbol or "FPT")
            if len(instruments) != 1:
                raise ValueError("Symbol is ambiguous in the Watchlist")
            result = stock_report(settings, args.sessions, as_of, options["window_days"], instruments[0])
    except (OSError, ValueError, KeyError, DnseError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, default=str))
    return 0
