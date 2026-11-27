"""CLI for reproducible backtests and paper accounts using only synthetic candles."""

import argparse
import json
import re
import sqlite3
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .history import MARKET_TZ
from .providers.dnse_client import DnseError
from .settings import PROJECT_ROOT, load_settings
from .signals.engine import RULE_VERSION
from .simulation.config import Rules, load_rules
from .simulation.mock_series import make_series, universe
from .simulation.replay import EXECUTION_VERSION, replay
from .simulation.storage import create_account, read_account, read_backtest, save_backtest, save_paper


def main(section: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"python -m vietnam_stock_bot.cli {section}")
    sub = parser.add_subparsers(dest="command", required=True)
    commands = ("run", "report") if section == "backtest" else ("init", "run", "status", "positions", "history")
    for name in commands:
        command = sub.add_parser(name)
        command.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
        if section == "paper":
            command.add_argument("--account", default="practice")
        if name == "run":
            command.add_argument("--mock", action="store_true", required=True)
        if name in {"run", "init"}:
            command.add_argument("--as-of", type=datetime.fromisoformat)
        if name == "init" or (section == "backtest" and name == "run"):
            command.add_argument("--start", type=date.fromisoformat)
            command.add_argument("--symbol", type=str.upper, help="Use one enabled symbol instead of the Watchlist")
            command.add_argument("--rules", type=Path, default=PROJECT_ROOT / "config/simulation.toml")
        if name == "run":
            command.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.config)
        path = settings.database.with_suffix(".simulation.sqlite3")
        if section == "backtest" and args.command == "report":
            print(json.dumps(read_backtest(path)))
            return 0

        if section == "paper" and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", args.account):
            raise ValueError("Invalid paper account name")

        if args.command == "init" or (section == "backtest" and args.command == "run"):
            as_of = _as_of(args.as_of)
            local_day = as_of.astimezone(MARKET_TZ).date()
            start = args.start or local_day - timedelta(days=29)
            if start > local_day:
                raise ValueError("Simulation start cannot be after as_of")
            source, instruments = universe(settings, args.symbol)
            configuration = {
                "start": start.isoformat(), "watchlist_source": source, "instruments": instruments,
                "rules": asdict(load_rules(args.rules)), "lookback": settings.history_lookback_sessions,
                "strategy_version": RULE_VERSION, "execution_version": EXECUTION_VERSION,
                "source": "MOCK",
            }
            if args.command == "init":
                create_account(path, args.account, configuration)
                print(json.dumps({"account": args.account, "source": "MOCK", "status": "initialized"}))
                return 0
            report = _run(configuration, args.sessions, as_of)
            save_backtest(path, report)
            print(json.dumps(report))
            return 0

        configuration, last = read_account(path, args.account)
        report = last[1] if last else None
        if args.command == "run":
            as_of = _as_of(args.as_of)
            if (configuration["strategy_version"], configuration["execution_version"]) != (
                RULE_VERSION, EXECUTION_VERSION,
            ):
                raise ValueError("Paper account uses a different strategy or execution version")
            report, inserted = save_paper(
                path, args.account, as_of.isoformat(), _run(configuration, args.sessions, as_of),
            )
            output = {"saved": inserted, "as_of": report["analysis_window"]["as_of"],
                      "portfolio": report["portfolio"], "metrics": report["metrics"]}
        elif args.command == "positions":
            output = {
                "open": report["portfolio"]["positions"] if report else {},
                "closed": report["closed_positions"] if report else [],
            }
        elif args.command == "history":
            output = {
                "orders": report["orders"] if report else [],
                "open_orders": report["open_orders"] if report else [],
                "executions": report["executions"] if report else [],
                "portfolio_history": report["equity_curve"] if report else [],
            }
        else:
            output = {
                "configuration": configuration, "latest_as_of": last[0] if last else None,
                "portfolio": report["portfolio"] if report else {"cash_vnd": configuration["rules"]["initial_cash_vnd"]},
                "excluded_instruments": report["excluded_instruments"] if report else [],
            }
        print(json.dumps({"account": args.account, "source": "MOCK", **output}))
        return 0
    except (OSError, ValueError, TypeError, sqlite3.Error, DnseError) as error:
        parser.exit(1, f"{error}\n")


def _as_of(value: datetime | None) -> datetime:
    stamp = value or datetime.now(timezone.utc)
    if stamp.utcoffset() is None:
        raise ValueError("as_of must include a UTC offset")
    return stamp.astimezone(timezone.utc)


def _run(configuration: dict, calendar: Path, as_of: datetime) -> dict:
    series, excluded = make_series(configuration["instruments"], calendar, as_of)
    report = replay(
        series, Rules(**configuration["rules"]), start=date.fromisoformat(configuration["start"]),
        as_of=as_of, lookback=configuration["lookback"],
    )
    if excluded and report["data_status"] == "MOCK":
        report["data_status"] = "INCOMPLETE"
    return report | {"excluded_instruments": excluded, "watchlist_source": configuration["watchlist_source"]}
