"""Local evidence only. Explicitly opt-in Telegram private command polling."""
import argparse
import logging
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import os
import re
import sqlite3
import time

logger = logging.getLogger("vietnam_stock_bot.assistant")

from ..chart_cli import build
from ..charts import png_bytes
from ..reports.analyst import answer, approved_facts, company, reviewed_facts, usage_path
from ..reports import gemini_analyst
from ..reports.market_context import market_context
from ..settings import PROJECT_ROOT, load_settings
from ..runtime_config import load_runtime
from ..storage.watchlist import list_watchlist
from .config import load_telegram_settings
from .formatter import Notice, format_html_notice, watchlist_notice
from .service import require_telegram, send_chart, send_notice
from .telegram import TelegramClient, TelegramError

COMMANDS = {"/market", "/watchlist", "/analysis", "/news", "/valuation", "/compare", "/risk", "/chart", "/ask",
            "/ai", "/ai_status"}
HELP = "Dùng /market, /watchlist, /analysis FPT, /news FPT, /valuation FPT, /compare FPT HPG, /risk, /chart FPT 30, /ask FPT câu hỏi, /ai FPT câu hỏi hoặc /ai_status."


def authorized(update, chat_id, owner_id, now):
    """Return (text, reason_code). text is None when rejected; reason_code explains why."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None, "NOT_MESSAGE"
    chat = message.get("chat")
    actor = message.get("from")
    stamp = message.get("date")
    if not isinstance(chat, dict):
        return None, "NO_CHAT"
    if not isinstance(actor, dict):
        return None, "NO_ACTOR"
    if chat.get("type") != "private":
        return None, "NOT_PRIVATE_CHAT"
    if type(chat.get("id")) is not int:
        return None, "CHAT_ID_NOT_INT"
    if type(actor.get("id")) is not int:
        return None, "ACTOR_ID_NOT_INT"
    if chat["id"] != chat_id:
        return None, "CHAT_ID_MISMATCH"
    if actor["id"] != owner_id:
        return None, "ACTOR_ID_MISMATCH"
    if actor.get("is_bot") is not False:
        return None, "ACTOR_IS_BOT"
    if type(stamp) is not int:
        return None, "DATE_NOT_INT"
    age = now.timestamp() - stamp
    if not 0 <= age <= 120:
        return None, f"DATE_TOO_OLD age={age:.0f}s"
    if "forward_origin" in message:
        return None, "FORWARDED_MESSAGE"
    if "sender_chat" in message:
        return None, "SENDER_CHAT"
    text = message.get("text")
    if not isinstance(text, str) or not 0 < len(text) <= 320:
        return None, "INVALID_TEXT"
    return text, None


def _ai_status(settings, now):
    info = gemini_analyst.status(usage_path(settings), now)
    return [
        f"Gemini · {info['model'] or '—'} · {info['connection']}",
        f"Free Tier: {info['free_tier']} · Chính sách: {info['policy']}",
        f"AI qua Telegram: {'BẬT' if os.getenv('TELEGRAM_AI_ENABLED') == 'true' else 'TẮT'}",
        f"Lượt HTTP đã dùng / còn lại: {info['attempts_today']} / {info['quota_remaining']}",
        f"Cache hit: {info['cache_hits_today']} · Token: {info['tokens_today']}",
        f"Reset Pacific: {info['quota_reset_pacific']}",
        f"Reset giờ Việt Nam: {info['quota_reset_vietnam']}",
    ]


def _ai_reply(settings, symbol, question, now, *, authorized_live):
    state = "PREVIEW · Chỉ đọc cục bộ"
    if authorized_live:
        state = "AI qua Telegram đang tắt · Chỉ đọc cục bộ"
        if os.getenv("TELEGRAM_AI_ENABLED") == "true":
            try:
                result = gemini_analyst.analyze(
                    usage_path(settings), approved_facts(reviewed_facts(), symbol, now), now, approved=True,
                )
                state = "Gemini · Cache hit" if result["cached"] else "Gemini · HTTP 200"
            except ValueError as error:
                state = f"{error} · Dùng dữ liệu cục bộ"
            except (OSError, sqlite3.Error):
                state = "GEMINI_LEDGER_UNAVAILABLE · Dùng dữ liệu cục bộ"
    report = company(settings, symbol, now, 7)
    lines = [symbol, state, "Chế độ báo cáo: " + report["mode"]]
    if question:
        result = answer(report, question)
        lines.extend(["Dữ kiện", *result["facts"], "Nhận định", result["inference"], *result["scenarios"],
                      *result["references"][:3]])
        lines.append("Gemini chỉ nhận dữ kiện số đã duyệt. Câu hỏi được xử lý cục bộ.")
    lines.extend(report["analysis"][section] for section in ("summary", "valuation", "risks", "watch"))
    lines.extend(report["source_refs"][:3])
    return lines


def dispatch(text, settings, now, *, authorized_live=False):
    parts = text.split(maxsplit=2)
    if not parts or parts[0] not in COMMANDS:
        return None
    command, *args = parts
    source, entries = list_watchlist(settings)
    enabled = {entry.symbol for entry in entries if entry.enabled}
    lines = []
    if command == "/watchlist" and not args:
        return watchlist_notice(entries, source, now, trading_enabled=False)
    if command == "/ai_status" and not args:
        lines = _ai_status(settings, now)
    elif command == "/ai" and args and args[0].upper() in enabled:
        lines = _ai_reply(settings, args[0].upper(), args[1] if len(args) > 1 else None, now,
                          authorized_live=authorized_live)
    elif command == "/market" and not args:
        context = market_context(now)
        lines = [context["scope"], "Độ phủ bối cảnh: "+context["status"],
                 *[f"{row['code']} · {row.get('value', row['status'])} · {row['url']}" for row in context["rows"]]]
    elif command == "/risk" and not args:
        lines = ["DNSE đang khóa hợp đồng. Định giá thiếu đầu vào không tạo kết luận.",
                 "Giá, thanh khoản và bối cảnh thị trường cần nguồn đã nghiệm thu."]
    elif command in {"/analysis", "/news", "/valuation", "/compare", "/chart", "/ask"}:
        needed = 2 if command in {"/compare", "/chart", "/ask"} else 1
        if len(args) != needed or args[0].upper() not in enabled:
            lines = [HELP]
        else:
            symbol = args[0].upper()
            if command == "/chart":
                if args[1] in {"7", "14", "30", "90"}:
                    return argparse.Namespace(kind="stock", symbol=symbol, as_of=now, days=int(args[1]),
                                              sessions=PROJECT_ROOT/"config/hose-sessions.csv")
                lines = [HELP]
            else:
                report = company(settings, symbol, now, 7)
                if command == "/ask":
                    result = answer(report, args[1])
                    lines = ["Dữ kiện", *result["facts"], "Suy luận", result["inference"],
                             "Kịch bản", *result["scenarios"], *result["references"]]
                elif command == "/news":
                    lines = [f"{row['published_at'][:10]} · {row['title']} · {row['potential_impact']} · {row['url']}"
                             for row in report["news"][:6]]
                    lines.extend(dict.fromkeys(row["attribution"] for row in report["news"][:6] if row.get("attribution")))
                    if not lines:
                        lines = ["Chưa có tin đã đối chiếu trong phạm vi nguồn hiện có."]
                elif command == "/valuation":
                    lines = [f"{row['code']} · {row['value'] or row['status']}" for row in report["valuation"]["metrics"]]
                elif command == "/compare":
                    other = args[1].upper()
                    if other not in enabled or other == symbol:
                        lines = [HELP]
                    else:
                        second = company(settings, other, now, 7)
                        lines = [f"{item['symbol']} · định giá {item['valuation']['status']} · "
                                 f"tin {len(item['news'])} · tài chính {item['data_completeness']['financial']}"
                                 for item in (report, second)]
                        lines.extend(sorted(set(report["source_refs"] + second["source_refs"])))
                else:
                    lines = [symbol, *(f"{key} · {value}" for key, value in report["analysis"].items()),
                             *report["source_refs"]]
    else:
        lines = [HELP]
    return Notice("assistant_reply", "Công bố công khai và phân tích cục bộ", now, "LOCAL", "\n".join(lines))


def poll_once(client, telegram, owner, settings, now, history):
    scope = sha256(telegram.token.encode()).hexdigest()
    logger.debug("POLLING_STARTED scope=%s", scope[:12])
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS assistant_poll(scope TEXT PRIMARY KEY, next_id INTEGER, last_reply REAL)")
        cursor = db.execute("SELECT next_id FROM assistant_poll WHERE scope=?", (scope,)).fetchone()
    offset = cursor[0] if cursor else None
    updates = client.get_updates(offset)
    logger.debug("GET_UPDATES_OK offset=%s count=%d", offset, len(updates))

    if not updates:
        logger.debug("UPDATES_RECEIVED count=0")
        return 0

    logger.info("UPDATES_RECEIVED count=%d", len(updates))
    delivered = 0
    for update in sorted(updates, key=lambda item: item["update_id"]):
        ident = update["update_id"]
        text, reason = authorized(update, telegram.chat_id, owner, now)
        if text and text.split(maxsplit=1)[0] not in COMMANDS:
            text = None
            reason = "NOT_COMMAND"

        with closing(sqlite3.connect(history)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("SELECT next_id,last_reply FROM assistant_poll WHERE scope=?", (scope,)).fetchone()
            if cursor and ident < cursor[0]:
                logger.debug("OFFSET_SKIP update_id=%d next_id=%d", ident, cursor[0])
                continue
            reply = bool(text and (not cursor or now.timestamp() - cursor[1] >= 6))
            db.execute("INSERT OR REPLACE INTO assistant_poll VALUES (?,?,?)",
                       (scope, ident + 1, now.timestamp() if reply else (cursor[1] if cursor else 0)))
        logger.debug("OFFSET_UPDATED update_id=%d next_id=%d reply=%s", ident, ident + 1, reply)

        if not reply:
            if reason:
                logger.info("MESSAGE_REJECTED update_id=%d reason=%s", ident, reason)
            else:
                logger.info("MESSAGE_REJECTED update_id=%d reason=rate_limit", ident)
            continue

        logger.info("MESSAGE_ACCEPTED update_id=%d", ident)
        key = f"{scope[:12]}:{ident}"
        try:
            command = text.split(maxsplit=1)[0]
            logger.debug("COMMAND_PARSED update_id=%d command=%s", ident, command)
            content = (dispatch(text, settings, now, authorized_live=True)
                       if command == "/ai" else dispatch(text, settings, now))
            if isinstance(content, argparse.Namespace):
                logger.info("COMMAND_EXECUTED update_id=%d command=%s kind=chart", ident, command)
                report, figure, caption, _ = build(content, settings)
                png = png_bytes(figure)
                logger.debug("CHART_GENERATED update_id=%d bytes=%d", ident, len(png))
                result = send_chart(telegram, history, report, png, caption,
                                    kind="stock_chart", event_key=key)
            elif content:
                logger.info("COMMAND_EXECUTED update_id=%d command=%s kind=message", ident, command)
                result = send_notice(telegram, history, content, event_key=key)
            else:
                logger.debug("COMMAND_EMPTY update_id=%d command=%s", ident, command)
                continue
            delivered += result == "sent"
        except ValueError as error:
            logger.warning("COMMAND_ERROR update_id=%d error=%s", ident, error)
            send_notice(telegram, history, Notice("assistant_reply", "LOCAL", now, "NO_DATA",
                                                 "Dữ liệu hoặc tham số chưa đủ cho yêu cầu."), event_key=key)
    return delivered


def run_assistant(settings, *, should_stop=None, on_ready=None):
    telegram = load_telegram_settings()
    require_telegram(telegram, recipient=True)
    if telegram.chat_id is None or telegram.chat_id <= 0:
        raise ValueError("Telegram Assistant cần private chat cá nhân")

    owner = telegram.assistant_user_id
    if owner is None:
        owner = telegram.chat_id
        logger.warning("TELEGRAM_ASSISTANT_USER_ID not configured; falling back to TELEGRAM_CHAT_ID=%s", owner)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(owner)) or int(owner) >= 2**63:
        raise ValueError("Thiếu hoặc sai TELEGRAM_ASSISTANT_USER_ID")
    owner = int(owner)

    client = TelegramClient(telegram.token)
    history = settings.database.with_suffix(".telegram.sqlite3")
    logger.info("POLLING_STARTED chat_id=%s owner_id=%s", telegram.chat_id, owner)
    from ..windows_app import app_lock
    with app_lock("telegram-assistant"):
        if on_ready is not None:
            on_ready()
        while should_stop is None or not should_stop():
            delay = 6
            try:
                delivered = poll_once(client, telegram, owner, settings, datetime.now(timezone.utc), history)
                if delivered > 0:
                    print(f"Đã xử lý {delivered} phản hồi", flush=True)
                else:
                    logger.debug("Đã xử lý %d phản hồi", delivered)
            except TelegramError as error:
                logger.warning("TELEGRAM_API_ERROR code=%s uncertain=%s", error.code, error.uncertain)
                if should_stop is None or error.code in {"AUTHENTICATION_FAILED", "PERMISSION_DENIED"}:
                    raise
                print(f"Telegram Assistant: {error}", flush=True)
                delay = max(delay, min(error.retry_after or 0, 3600))
            if should_stop is None:
                return
            for _ in range(delay * 2):
                if should_stop():
                    return
                time.sleep(.5)


def main(argv):
    parser = argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli assistant")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--live", action="store_true")
    modes.add_argument("--preview")
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    try:
        load_runtime()
        if args.preview is not None:
            if args.watch:
                raise ValueError("Chế độ xem trước chỉ chạy một lần")
            content = dispatch(args.preview, settings, datetime.now(timezone.utc))
            print(format_html_notice(content) if isinstance(content, Notice) else
                  "Lệnh biểu đồ hợp lệ" if content else HELP)
            return 0
        run_assistant(settings, should_stop=(lambda: False) if args.watch else None)
        return 0
    except KeyboardInterrupt:
        return 0
    except (TelegramError, ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
