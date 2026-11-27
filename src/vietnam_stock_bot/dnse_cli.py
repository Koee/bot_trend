"""DNSE commands for validating configuration and importing closed daily candles."""

import argparse
import json
import sqlite3
import tomllib
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from .credentials import CredentialConfigurationError, load_dnse_credentials
from .dnse_diagnostic import SIGNING_PROFILE, run_diagnostic
from .dnse_update import apply_batches, get_plan, venue_sessions
from .history import MARKET_TZ
from .providers.dnse_client import DnseClient, DnseError
from .providers.dnse_data import import_bounds, load_sessions, normalize_rows, storage_contract
from .providers.dnse_reference import PATHS, execute, request_for
from .settings import PROJECT_ROOT, load_settings
from .storage.database import StoredCandleConflict, read_dnse_daily, save_dnse_daily
from .storage.watchlist import list_watchlist


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli dnse")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-config", help="Validate the documented DNSE contract locally")
    check.add_argument("--contract", required=True, type=Path)
    diagnostic = commands.add_parser(
        "diagnose", help="Inspect FPT, HPG or SCS HOSE/D1 data without persistence",
    )
    diagnostic.add_argument("--contract", required=True, type=Path)
    diagnostic.add_argument("--sessions", required=True, type=Path)
    diagnostic_window = diagnostic.add_mutually_exclusive_group()
    diagnostic_window.add_argument("--session-count", type=int, choices=range(1, 11), default=5)
    diagnostic_window.add_argument(
        "--boundary-timestamp", type=int,
        help="Unix seconds of a known candle; run up to four exact from/to probes",
    )
    diagnostic.add_argument("--timeout", type=float, default=10)
    diagnostic.add_argument("--symbol", type=str.upper, choices=["FPT", "HPG", "SCS"], default="FPT")
    diagnostic.add_argument("--end-session", type=date.fromisoformat, help="End a sample on a historical closed session")
    diagnostic.add_argument("--save", action="store_true", help="Reserved, requires confirmed raw export rights")
    diagnostic.add_argument("--live", action="store_true", required=True, help="Allow live requests (one sample or up to four boundary probes)")
    update = commands.add_parser("update", help="Plan or apply bounded FPT/HOSE/D1 increments")
    mode = update.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="Read calendar and SQLite only")
    mode.add_argument("--live", action="store_true", help="Approve live requests after the contract gate")
    update.add_argument("--symbol", default="FPT")
    update.add_argument("--exchange", choices=["HOSE", "UPCOM", "HNX"], default="HOSE")
    update.add_argument("--timeframe", choices=["D1"], default="D1")
    update.add_argument("--mode", choices=["strict", "buffered_window"], default="buffered_window")
    update.add_argument("--audit", type=int, choices=range(1, 11), default=0,
                        help="Recheck this many already stored closed sessions without overwriting them")
    update.add_argument("--max-batches", type=int, choices=range(1, 6), default=1)
    update.add_argument("--timeout", type=float, default=10)
    update.add_argument("--retries", type=int, choices=range(0, 3), default=0)
    status = commands.add_parser("readiness", help="Inspect venue calendars and DNSE SQLite coverage for enabled symbols")
    rights = commands.add_parser("permissions", help="Check functional data gates without reading credentials")
    analyze = commands.add_parser("analyze", help="Analyze approved DNSE SQLite data without API requests")
    analyze.add_argument("--symbol", type=str.upper)
    analyze.add_argument("--days", type=int, choices=(7, 14, 30), default=7)
    reference = commands.add_parser("reference", help="Plan or inspect one documented market data request")
    reference.add_argument("kind", choices=PATHS)
    reference.add_argument("--symbol", type=str.upper, default="FPT")
    reference.add_argument("--exchange", choices=["HOSE", "UPCOM", "HNX"], default="HOSE")
    reference.add_argument("--page", type=int, choices=range(0, 20), default=0)
    reference_mode = reference.add_mutually_exclusive_group(required=True)
    reference_mode.add_argument("--plan", action="store_true")
    reference_mode.add_argument("--live", action="store_true")
    for operation in (reference, rights, analyze):
        operation.add_argument("--contract", type=Path, default=PROJECT_ROOT / "config/dnse-contract.toml")
        operation.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    for operation in (update, status):
        operation.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
        operation.add_argument("--contract", type=Path, default=PROJECT_ROOT / "config/dnse-contract.toml")
        operation.add_argument("--calendar-dir", type=Path, default=PROJECT_ROOT / "config")
    for command, help_text in (
        ("smoke", "Fetch and store the latest 10 closed FPT D1 reference sessions"),
        ("fetch", "Fetch and store HOSE daily candles for the supplied closed sessions"),
        ("read", "Read stored DNSE daily candles and check duplicates"),
    ):
        operation = commands.add_parser(command, help=help_text)
        operation.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
        operation.add_argument("--symbol", default="FPT")
        operation.add_argument("--exchange", choices=["HOSE"], default="HOSE")
        operation.add_argument("--timeframe", choices=["D1"], default="D1")
        if command != "read":
            operation.add_argument("--contract", type=Path, required=True)
            operation.add_argument("--sessions", type=Path, required=True)
            operation.add_argument("--timeout", type=float, default=10)
            operation.add_argument("--retries", type=int, default=2)
            operation.add_argument("--live", action="store_true", required=True)
    for command in (check, commands.choices["smoke"], commands.choices["fetch"]):
        command.add_argument(
            "--mode", choices=["strict", "buffered_window"], default="strict",
            help="Use strict endpoint bounds or a one-second buffer for FPT/HOSE/D1",
        )
    args = parser.parse_args(argv)

    try:
        if args.command == "check-config":
            storage_contract(args.contract, args.mode)
            print(f"DNSE contract: configured locally ({args.mode}); no API request")
            return 0

        if args.command == "diagnose":
            if args.save:
                raise DnseError("CONTRACT_BLOCKED: raw diagnostic export permission is unconfirmed")
            return run_diagnostic(
                args.contract, args.sessions, args.session_count, args.timeout, None,
                boundary_timestamp=args.boundary_timestamp, symbol=args.symbol, end_session=args.end_session,
            )

        settings = load_settings(args.config)
        if args.command == "analyze":
            from .live_data import live_stock

            _, entries = list_watchlist(settings)
            chosen = [entry for entry in entries if entry.enabled and (not args.symbol or entry.symbol == args.symbol)]
            if not chosen or (args.symbol and len(chosen) != 1):
                raise DnseError("Select an unambiguous enabled Watchlist symbol")
            now = datetime.now(timezone.utc)
            reports = [live_stock(settings, args.contract, entry.symbol, entry.exchange, now, args.days)
                       for entry in chosen]
            print(json.dumps(reports, default=str))
            return 0
        if args.command == "permissions":
            from .live_data import has_permission

            configured, blocked = _local_contract(args.contract)
            functions = dict.fromkeys(("in_memory_analysis", "backtesting", "local_dashboard",
                                       "local_png", "telegram", "mt5", "external_ai"), "CONTRACT_BLOCKED")
            if configured and has_permission(configured, "in_memory_analysis"):
                functions["in_memory_analysis"] = "FPT_HOSE_D1_CONFIGURED_LOCALLY"
                if has_permission(configured, "local_dashboard"):
                    functions["local_dashboard"] = "FPT_HOSE_D1_CONFIGURED_LOCALLY"
            print(json.dumps({"read_only_diagnostic": "EXPLICIT_LIVE_OPT_IN; NO_PERSISTENCE",
                              "local_persistent_storage": "CONTRACT_BLOCKED" if blocked else
                              "FPT_HOSE_D1_CONFIGURED_LOCALLY; LIVE_TEST_REQUIRED",
                              "storage_detail": blocked,
                              **functions}))
            return 0
        if args.command == "reference":
            return _reference(args, settings)
        if args.command == "readiness":
            return _readiness(args, settings, datetime.now(timezone.utc))
        symbol = args.symbol.strip().upper()
        if args.command == "update":
            return _update(args, settings, symbol, datetime.now(timezone.utc))
        if args.command == "read":
            rows = read_dnse_daily(settings.database, symbol, args.exchange)
            keys = {(row["opened_at_utc"], row["price_basis"]) for row in rows}
            print(json.dumps({"rows": rows, "duplicates": len(rows) - len(keys)}))
            return 0 if len(rows) == len(keys) else 1

        contract = storage_contract(args.contract, args.mode, scope=f"{symbol}/{args.exchange}/{args.timeframe}")
        sessions = load_sessions(args.sessions)
        now = datetime.now(timezone.utc)
        if args.command == "smoke":
            if symbol not in {"FPT", "HPG"}:
                raise DnseError("DNSE smoke test is restricted to FPT or HPG")
            if not min(sessions) <= now.astimezone(MARKET_TZ).date() <= max(sessions):
                raise DnseError("CALENDAR_OUT_OF_RANGE")
            closed = sorted(day for day, (_, closing) in sessions.items() if closing <= now)
            if len(closed) < 10:
                raise DnseError("DNSE smoke test requires 10 closed reference sessions")
            sessions = {day: sessions[day] for day in closed[-10:]}
        elif any(closing > now for _, closing in sessions.values()):
            raise DnseError("Fetch requires closed reference sessions")

        start, end = import_bounds(sessions, contract, args.mode)
        credentials = load_dnse_credentials()
        client = _client(credentials, contract, args)
        rows = client.history(symbol, start, end)
        received = datetime.now(timezone.utc)
        bars = normalize_rows(rows, sessions, contract, received)
        stored = save_dnse_daily(
            settings.database, symbol, args.exchange, contract["price_basis"], bars, received,
        )
        print(json.dumps({
            "source": "DNSE", "quality": "single-source; not independently verified",
            "credentials_source": credentials.source, "http_status": 200, "schema": "valid",
            "valid_candles": len(bars), "first_session": str(bars[0].session_date),
            "last_session": str(bars[-1].session_date), "price_unit": "VND",
            "price_basis": contract["price_basis"], "storage": stored,
        }))
        return 0
    except (DnseError, CredentialConfigurationError) as error:
        parser.exit(1, f"{error}\n")
    except StoredCandleConflict:
        parser.exit(1, "HISTORY_REVISION_DETECTED: conflicting batch rolled back; original candles preserved\n")
    except sqlite3.IntegrityError:
        parser.exit(1, "SQLite rejected the DNSE batch; changes rolled back\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, ZoneInfoNotFoundError):
        parser.exit(1, "DNSE configuration, input or SQLite operation failed\n")


def _client(credentials, contract, args):
    return DnseClient(
        credentials, date_header=contract["date_header"],
        sign_query=contract["request_target"] == "path_and_query",
        version=contract.get("version"), timeout=args.timeout, retries=args.retries,
        pagination=contract.get("pagination", "reject"),
        signed_date_field=contract["signed_date_field"],
    )


def _reference(args, settings):
    source, entries = list_watchlist(settings)
    enabled = [row for row in entries if row.enabled]
    expected = {row.symbol: row.exchange for row in enabled}
    if len(expected) != len(enabled) or any(venue not in {"HOSE", "UPCOM", "HNX"} for venue in expected.values()):
        raise DnseError("Reference requires unambiguous Watchlist exchanges")
    profile = tomllib.loads(args.contract.read_text(encoding="utf-8-sig")).get("dnse", {})
    if any(profile.get(key) != value for key, value in SIGNING_PROFILE.items()):
        raise DnseError("DNSE reference requires the reviewed signing profile")
    path, query = request_for(args.kind, expected, args.symbol, args.exchange, args.page)
    if args.plan:
        print(json.dumps({"method": "GET", "path": path, "query": query,
                          "watchlist_source": source, "watchlist": expected,
                          "request_sent": False, "response_schema": "UNVERIFIED" if args.kind == "working-dates"
                          else "DOCUMENTED_FIELDS"}))
        return 0
    if args.kind == "working-dates":
        raise DnseError("CONTRACT_BLOCKED: Working Dates response schema unverified")
    client = DnseClient(load_dnse_credentials(), date_header=profile["date_header"], sign_query=False,
                        version=profile["version"], signed_date_field=profile["signed_date_field"], retries=0)
    report = execute(client, args.kind, path, query, expected, args.symbol, args.exchange, args.page)
    print(json.dumps(report, ensure_ascii=True))
    return int(args.kind == "instruments" and any(row["status"] != "MATCH" for row in report["rows"]))


def _local_contract(path, mode="buffered_window", scope=None):
    try:
        return storage_contract(path, mode, scope=scope), None
    except (DnseError, OSError, ValueError, TypeError, AttributeError) as error:
        return None, str(error) if isinstance(error, DnseError) else "Invalid local contract"


def _update(args, settings, symbol, now):
    if symbol not in {"FPT", "HPG"} or (args.exchange, args.timeframe) != ("HOSE", "D1"):
        raise DnseError("Incremental DNSE import is restricted to FPT or HPG on HOSE/D1")
    contract, blocked = _local_contract(args.contract, args.mode, f"{symbol}/{args.exchange}/{args.timeframe}")
    if args.live and blocked:
        raise DnseError(blocked)
    sessions = venue_sessions(args.calendar_dir, args.exchange)
    plan = get_plan(settings, sessions, symbol=symbol, exchange=args.exchange,
                    basis=contract["price_basis"] if contract else None, now=now, audit=args.audit)
    result = {"symbol": symbol, "exchange": args.exchange, "timeframe": "D1", "source": "DNSE",
              "contract": "CONTRACT_BLOCKED" if blocked else "CONFIGURED_LOCALLY",
              "contract_detail": blocked, **plan}
    if args.live and plan["batches"]:
        client = _client(load_dnse_credentials(), contract, args)
        result["storage"] = apply_batches(
            settings, sessions, plan, contract, client, symbol=symbol, exchange=args.exchange,
            max_batches=args.max_batches, clock=lambda: datetime.now(timezone.utc), mode=args.mode,
        )
        result["after"] = get_plan(settings, sessions, symbol=symbol, exchange=args.exchange,
                                   basis=contract["price_basis"], now=now)
    print(json.dumps(result, default=str))
    return 0


def _readiness(args, settings, now):
    source, entries = list_watchlist(settings)
    contract, blocked = _local_contract(args.contract)
    calendars = {}
    instruments = []
    for entry in entries:
        if not entry.enabled:
            continue
        exchange = entry.exchange
        if exchange not in calendars:
            try:
                calendars[exchange] = venue_sessions(args.calendar_dir, exchange) if exchange else None
            except (DnseError, ValueError, OSError):
                calendars[exchange] = None
        allowed_scope = (entry.symbol, exchange) == ("FPT", "HOSE")
        row = {"symbol": entry.symbol, "exchange": exchange, "timeframe": "D1", "source": "DNSE",
               "status": "CONFIGURED_LOCALLY" if allowed_scope and not blocked else "CONTRACT_BLOCKED"}
        try:
            if not calendars[exchange]:
                raise DnseError("VENUE_CALENDAR_NOT_VERIFIED")
            plan = get_plan(settings, calendars[exchange], symbol=entry.symbol, exchange=exchange,
                            basis=contract["price_basis"] if contract and allowed_scope else None, now=now)
            row.update({key: plan[key] for key in
                        ("coverage", "stored_sessions", "calendar_sessions", "latest_stored", "latest_closed")})
        except (DnseError, ValueError) as error:
            row.update(coverage="NO_DATA" if not calendars[exchange] else "INVALID", detail=str(error))
        instruments.append(row)
    print(json.dumps({"watchlist_source": source, "contract_detail": blocked,
                      "trading_enabled": settings.trading_enabled, "instruments": instruments}, default=str))
    return 0
