"""CLI commands for the watchlist and offline market monitor."""

import argparse
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .market.mock_quotes import mock_overview
from .market.monitor import overview_row
from .market.state import CycleBusy
from .market.workflow import monitoring_status, provider_status, run_cycle
from .credentials import CredentialConfigurationError
from .notifications.telegram import TelegramError
from .providers.dnse_client import DnseError
from .providers.dnse_data import load_sessions
from .settings import PROJECT_ROOT, load_settings
from .storage.watchlist import change_watchlist, list_watchlist, sync_watchlist


def main(section: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"python -m vietnam_stock_bot.cli {section}")
    commands = parser.add_subparsers(dest="command", required=True)
    if section == "watchlist":
        commands.add_parser("list", help="List watchlist entries and their source")
        commands.add_parser("sync", help="Apply structured YAML and disable entries outside it")
        for action in ("add", "remove", "enable", "disable", "move"):
            operation = commands.add_parser(action, help=f"{action.capitalize()} a watchlist entry")
            operation.add_argument("--symbol", required=True)
            operation.add_argument("--exchange", required=action == "add")
            if action in {"add", "move"}:
                operation.add_argument("--group", required=True)
    else:
        overview = commands.add_parser("overview", help="Show synthetic offline quote fixtures")
        overview.add_argument("--mock", required=True, action="store_true")
        overview.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
        health = commands.add_parser("health", help="Check local DNSE contract and provider state")
        health.add_argument("--contract", type=Path, default=PROJECT_ROOT / "config/dnse-contract.toml")
        run = commands.add_parser("run", help="Run or preview a session-aware monitoring cycle")
        run.add_argument("--action", choices=["cycle", "health", "update", "report"], default="cycle")
        run.add_argument("--mock", action="store_true", help="Use explicitly synthetic fixtures")
        run.add_argument("--scheduled", action="store_true", help="Require today's trading session for market actions")
        send_mode = run.add_mutually_exclusive_group()
        send_mode.add_argument("--dry-run", action="store_true", help="Preview without writing state or sending")
        send_mode.add_argument("--send-live", action="store_true", help="Approve sending notifications to Telegram")
        run.add_argument("--contract", type=Path, default=PROJECT_ROOT / "config/dnse-contract.toml")
        run.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
        commands.add_parser("status", help="Read recent cycles, errors and notification history locally")
        ops = commands.add_parser("ops", help="Prepare local operational digests and alerts")
        ops.add_argument("--action", choices=("pre", "daily", "weekly", "alerts", "news-status"), required=True)
        ops.add_argument("--scheduled", action="store_true")
        ops.add_argument("--send-live", action="store_true", help="Approve delivery to the configured private Telegram chat")
        ops.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
    for operation in commands.choices.values():
        operation.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.config)
        if section == "watchlist" and args.command == "sync":
            print(json.dumps({"source": "sqlite", "synchronized": sync_watchlist(settings)}))
            return 0
        if section == "watchlist" and args.command != "list":
            change_watchlist(
                settings, args.command, args.symbol, args.exchange, getattr(args, "group", None),
            )
            print(json.dumps({"source": "sqlite", "action": args.command}))
            return 0

        if section == "market" and args.command == "run":
            result = run_cycle(
                settings, args.contract, args.sessions, action=args.action, mock=args.mock,
                scheduled=args.scheduled, dry_run=args.dry_run, send_live=args.send_live,
            )
            if result.get("report"):
                print(result.pop("report"))
            if result.get("snapshot"):
                result["snapshot"].pop("rows")
                result["snapshot"].pop("notable")
            print(json.dumps(result))
            return int(result["status"] == "error" or "delivery_error" in result)
        if section == "market" and args.command == "status":
            print(json.dumps(monitoring_status(settings)))
            return 0
        if section == "market" and args.command == "ops":
            from .market.operations import collector_status, run_operations, scheduled_slot
            from .notifications.config import load_telegram_settings
            from .runtime_config import load_runtime
            from .windows_app import BASE, component_status

            now = datetime.now(timezone.utc)
            news_path = BASE / "news-collector-status.json"
            components = load_runtime()
            if args.action == "news-status":
                if args.send_live:
                    raise ValueError("OPERATIONAL_STATUS_IS_LOCAL_ONLY")
                enabled = components["news-collector"]
                result = {"enabled": enabled, "worker": component_status("news-collector", enabled),
                          "last_run": collector_status(news_path, now)}
            else:
                sessions = load_sessions(args.sessions)
                if args.scheduled and scheduled_slot(args.action, now, sessions) is None:
                    print(json.dumps({"status": "SKIPPED_OUTSIDE_SLOT"}))
                    return 0
                telegram = load_telegram_settings() if args.send_live else None
                result = run_operations(settings, args.action, now, sessions, news_path,
                                        telegram=telegram, scheduled=args.scheduled)
            print(json.dumps(result))
            return 0

        source, entries = list_watchlist(settings)
        if section == "watchlist":
            items = [asdict(entry) for entry in entries]
            # Preserve the legacy CLI shape for a list with no explicit priorities.
            if all(entry.priority == "normal" for entry in entries):
                for item in items:
                    item.pop("priority")
            print(json.dumps({"source": source, "entries": items}))
            return 0

        now = datetime.now(timezone.utc)
        enabled = [entry for entry in entries if entry.enabled]
        if args.command == "overview":
            rows = mock_overview(enabled, now, load_sessions(args.sessions))
            print(json.dumps({"mode": "MOCK", "watchlist_source": source, "rows": rows}))
        else:
            status = provider_status(args.contract)
            contract_ready = status != "CONTRACT_BLOCKED"
            rows = [
                overview_row(entry, None, now=now, mock=False, provider_available=False,
                             contract_ready=contract_ready)
                for entry in enabled
            ]
            print(json.dumps({"mode": "OFFLINE", "provider": "DNSE", "status": status,
                              "watchlist_source": source, "rows": rows}))
        return 0
    except CycleBusy:
        print(json.dumps({"status": "skipped", "detail": "CYCLE_BUSY"}))
        return 2
    except (OSError, ValueError, sqlite3.Error, DnseError, TelegramError, CredentialConfigurationError) as error:
        parser.exit(1, f"{error}\n")
