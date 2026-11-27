"""Interactive Telegram setup and explicitly approved live notifications."""

import argparse
import json
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ..chart_cli import add_options, build
from ..charts import png_bytes
from ..credentials import CredentialConfigurationError
from ..market.mock_quotes import mock_overview
from ..market.time_window import reporting_dates
from ..providers.dnse_client import DnseError
from ..providers.dnse_data import load_contract, load_sessions
from ..settings import PROJECT_ROOT, load_settings
from ..storage.watchlist import list_watchlist
from .config import load_telegram_settings
from .formatter import Notice, format_html_notice, mock_market_notice, watchlist_notice
from .history import history_summary
from .service import require_telegram, send_chart, send_notice
from .telegram import TelegramClient, TelegramError


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli telegram")
    commands = parser.add_subparsers(dest="command", required=True)
    chart = commands.add_parser("chart", help="Send one MOCK chart as a Telegram photo")
    chart.add_argument("--kind", choices=("stock", "backtest", "trade"), default="stock")
    chart.add_argument("--live", required=True, action="store_true", help="Approve sending this photo")
    add_options(chart)
    commands.add_parser("check-config", help="Report local configuration without showing credentials")
    commands.add_parser("status", help="Show local configuration and notification history totals")
    for name, help_text in (
        ("get-chat-id", "Find private chats that sent the exact setup code"),
        ("check-connection", "Check the bot with Telegram getMe"),
        ("test-message", "Send a test message to the configured chat"),
        ("market-summary", "Send an explicitly MOCK market overview"),
        ("watchlist-summary", "Send the configured watchlist without price data"),
        ("system-health", "Send the local DNSE contract and trading status"),
    ):
        command = commands.add_parser(name, help=help_text)
        if name in {"market-summary", "watchlist-summary"}:
            mode = command.add_mutually_exclusive_group(required=True)
            mode.add_argument("--live", action="store_true", help="Approve sending this report")
            mode.add_argument("--preview", action="store_true", help="Print Telegram HTML locally")
            command.add_argument("--test-layout", action="store_true",
                                 help="Label this layout TEST and use a separate daily deduplication key")
        else:
            command.add_argument("--live", action="store_true", required=True, help="Approve this Telegram API call")
        if name == "get-chat-id":
            command.add_argument("--code", required=True, help="One-time code sent to the bot from your private chat")
        if name == "market-summary":
            command.add_argument("--mock", action="store_true", required=True)
            command.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")
    for name in ("status", "test-message", "market-summary", "watchlist-summary", "system-health"):
        commands.choices[name].add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    commands.choices["system-health"].add_argument(
        "--contract", type=Path, default=PROJECT_ROOT / "config/dnse-contract.toml",
    )
    args = parser.parse_args(argv)
    if args.command == "chart" and args.kind != "backtest" and args.symbol is None:
        chart.error("--symbol is required for stock and trade charts")

    try:
        preview = getattr(args, "preview", False)
        telegram = None if preview else load_telegram_settings()
        if args.command == "check-config":
            print(json.dumps(telegram.status()))
            return 0
        if args.command == "check-connection":
            require_telegram(telegram)
            TelegramClient(telegram.token).check_connection()
            print(json.dumps({"connection": "ok"}))
            return 0
        if args.command == "get-chat-id":
            if not re.fullmatch(r"[a-zA-Z0-9_-]{12,64}", args.code):
                raise ValueError("Use a random setup code with 12 to 64 letters, digits, underscores or hyphens")
            require_telegram(telegram)
            ids = TelegramClient(telegram.token).find_chat_ids(args.code)
            if len(ids) != 1 or ids[0] <= 0:
                raise ValueError("Expected one matching private chat; send a fresh unique setup code to the bot")
            print(json.dumps({"chat_id": ids[0]}))
            return 0

        settings = load_settings(args.config)
        path = settings.database.with_suffix(".telegram.sqlite3")
        if args.command == "status":
            print(json.dumps(telegram.status() | {"history": history_summary(path)}))
            return 0

        if not preview:
            require_telegram(telegram, recipient=True)
        if args.command == "chart":
            report, figure, caption, key = build(args, settings)
            outcome = send_chart(telegram, path, report, png_bytes(figure), caption,
                                 kind=f"{args.kind}_chart", event_key=key)
            print(json.dumps({"notification": f"{args.kind}_chart", "status": outcome}))
            return 1 if outcome == "rate_limited" else 0
        now = datetime.now(timezone.utc)
        if args.command in {"market-summary", "watchlist-summary"}:
            source, entries = list_watchlist(settings)
            if args.command == "market-summary":
                window = reporting_dates(now, settings.analysis_window_days)
                sessions = load_sessions(args.sessions)
                latest = None
                if min(sessions) <= window[1] <= max(sessions):
                    latest = max((day for day, (_, close) in sessions.items() if close <= now), default=None)
                notice = mock_market_notice(
                    mock_overview(entries, now, sessions), now, window=window, latest_session=latest,
                )
            else:
                notice = watchlist_notice(entries, source, now, trading_enabled=settings.trading_enabled)
        elif args.command == "system-health":
            try:
                load_contract(args.contract, mode="buffered_window")
            except (OSError, ValueError, TypeError, AttributeError, DnseError):
                status = "CONTRACT_BLOCKED"
                reason = "Dữ liệu DNSE chưa đủ điều kiện nhập."
            else:
                status = "OFFLINE"
                reason = "Đã kiểm tra cấu hình cục bộ. Chưa kiểm tra nguồn giá trực tiếp."
            notice = Notice("system_health", "LOCAL", now, status, "Giao dịch tự động: TẮT.", reason=reason)
        else:
            notice = Notice("test", "LOCAL", now, "TEST", "Tin nhắn thử nghiệm từ Vietnam Stock AI Bot.")

        event_key = None
        if getattr(args, "test_layout", False):
            notice = replace(notice, layout_test=True)
            event_key = f"layout-test-v1:{now.astimezone(settings.timezone).date().isoformat()}"
        if preview:
            print(format_html_notice(notice))
            return 0
        outcome = send_notice(telegram, path, notice, event_key=event_key)
        print(json.dumps({"notification": notice.kind, "status": outcome}))
        return 1 if outcome == "rate_limited" else 0
    except TelegramError as error:
        print(json.dumps({"error": error.code, "retry_after": error.retry_after,
                          "delivery_uncertain": error.uncertain}))
        return 1
    except ModuleNotFoundError:
        parser.exit(1, "Matplotlib is required for chart rendering\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, "Telegram local configuration or history is unavailable\n")
    except (ValueError, CredentialConfigurationError, DnseError) as error:
        parser.exit(1, f"{error}\n")
