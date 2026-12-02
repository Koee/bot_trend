"""Local evidence only. Explicitly opt-in Telegram private command polling."""
import argparse
import logging
from concurrent.futures import ThreadPoolExecutor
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
from ..reports.analyst import NEWS_LABELS, _metric_line, answer, approved_facts, company, evaluation_lines, reviewed_facts, usage_path
from ..reports import gemini_analyst
from ..reports.market_context import market_context
from ..settings import PROJECT_ROOT, load_settings
from ..runtime_config import load_runtime
from ..storage.watchlist import list_watchlist
from .config import load_telegram_settings
from .formatter import Notice, format_html_notice, watchlist_notice
from .interactive import COMMAND_HELP, STOCK_FEATURES, Menu, Page, authorized_callback, command_list, system_lines
from .service import require_telegram, send_chart, send_notice
from .telegram import TelegramClient, TelegramError

COMMANDS = {"/" + command for command in COMMAND_HELP}
HELP = "Mở /menu, chọn chức năng, mã và khoảng thời gian. Với Gemini, chọn mã rồi nhập câu hỏi. Bot sẽ hỏi xác nhận trước lượt gọi mới."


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
        f"Gemini runtime: {'BẬT' if info['enabled'] else 'TẮT'} · "
        f"AI qua Telegram: {'BẬT' if os.getenv('TELEGRAM_AI_ENABLED') == 'true' else 'TẮT'}",
        f"Lượt HTTP đã dùng / còn lại: {info['attempts_today']} / {info['quota_remaining']}",
        f"Cache hit: {info['cache_hits_today']} · Token: {info['tokens_today']}",
        f"Reset Pacific: {info['quota_reset_pacific']}",
        f"Reset giờ Việt Nam: {info['quota_reset_vietnam']}",
    ]


def _ai_reply(settings, symbol, question, now, *, authorized_live, state="PREVIEW · Chỉ đọc cục bộ"):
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


def dispatch(text, settings, now):
    parts = text.split(maxsplit=2)
    if not parts or parts[0] not in COMMANDS:
        return None
    command, *args = parts
    source, entries = list_watchlist(settings)
    enabled = {entry.symbol for entry in entries if entry.enabled}
    lines = []
    if command == "/watchlist" and not args:
        return watchlist_notice(entries, source, now, trading_enabled=False)
    if command in {"/start", "/menu"} and not args:
        return Menu().home(now)
    if command[1:] in STOCK_FEATURES and not args:
        return Menu().select(settings, command[1:], now)
    if command == "/help" and not args:
        lines = [HELP]
    elif command == "/status" and not args:
        lines = system_lines(settings, now)
    elif command == "/notable" and not args:
        reports = [company(settings, symbol, now, 7) for symbol in sorted(enabled)]
        events = sorted(((item["published_at"], report["symbol"], item["title"]) for report in reports
                         for item in report["news"]), reverse=True)
        lines = ["Công bố đáng theo dõi · Theo thời điểm công bố",
                 *[f"{stamp[:10]} · {symbol} · {title}" for stamp, symbol, title in events[:5]]]
        if len(lines) == 1:
            lines.append("Chưa có mã đủ dữ kiện trong nguồn hiện có.")
    elif command == "/ai_status" and not args:
        lines = _ai_status(settings, now)
    elif command == "/ai" and args and args[0].upper() in enabled:
        lines = _ai_reply(settings, args[0].upper(), args[1] if len(args) > 1 else None, now,
                          authorized_live=False)
    elif command == "/market" and not args:
        context = market_context(now)
        lines = [context["scope"], *[f"{row['code']} · kỳ {row['period']} · {row['value']} · {row['url']}"
                 for row in context["rows"] if row["status"] == "OFFICIAL_PERIOD_STATISTIC"],
                 "Thống kê phiên đã đối chiếu có trên Dashboard cục bộ." if any(
                     row["status"] == "OFFICIAL_SESSION_SNAPSHOT" for row in context["rows"])
                 else "Chưa có thống kê phiên đóng gần nhất đã đối chiếu."]
    elif command == "/risk" and not args:
        lines = ["DNSE đang khóa hợp đồng. Định giá thiếu đầu vào không tạo kết luận.",
                 "Giá, thanh khoản và bối cảnh thị trường cần nguồn đã nghiệm thu."]
    elif command in {"/analysis", "/news", "/financial", "/valuation", "/compare", "/chart", "/ask"}:
        needed = 2 if command in {"/compare", "/chart", "/ask"} else 1
        allowed = (needed, 2) if command in {"/analysis", "/news", "/financial"} else (needed,)
        has_days = len(args) == 2 and command in {"/analysis", "/news", "/financial"}
        if (len(args) not in allowed or args[0].upper() not in enabled
                or (has_days and args[1] not in {"7", "14", "30"})):
            lines = [HELP]
        else:
            symbol = args[0].upper()
            if command == "/chart":
                if args[1] in {"7", "14", "30", "90"}:
                    return argparse.Namespace(kind="stock", symbol=symbol, as_of=now, days=int(args[1]),
                                              sessions=PROJECT_ROOT/"config/hose-sessions.csv")
                lines = [HELP]
            else:
                report = company(settings, symbol, now, int(args[1]) if has_days else 7)
                if command == "/ask":
                    result = answer(report, args[1])
                    lines = ["Dữ kiện", *result["facts"], "Suy luận", result["inference"],
                             "Kịch bản", *result["scenarios"], *result["references"]]
                elif command == "/news":
                    lines = [f"{row['published_at'][:10]} · {row['title']} · {row['potential_impact']} · {row['url']}"
                             for row in report["news"][:6]]
                    lines.extend(dict.fromkeys(row["attribution"] for row in report["news"][:6] if row.get("attribution")))
                    if not lines:
                        status = report.get("data_completeness", {}).get("news")
                        lines = [NEWS_LABELS.get(status, "Chưa có tin đã đối chiếu trong phạm vi nguồn hiện có.")]
                elif command in {"/analysis","/financial","/valuation"} and "coverage" in report:
                    lines = evaluation_lines(report,valuation_only=command=="/valuation")
                elif command == "/valuation":
                    lines = [f"{row['code']} · {row['value'] or row['status']}" for row in report["valuation"]["metrics"]]
                elif command == "/compare":
                    other = args[1].upper()
                    if other not in enabled or other == symbol:
                        lines = [HELP]
                    else:
                        second = company(settings, other, now, 7)
                        lines = ["Dữ kiện theo kỳ của từng doanh nghiệp."]
                        for item in (report, second):
                            state = item.get("coverage", {})
                            lines.append(f"{item['symbol']} · {len(item['news'])} tin đã đối chiếu")
                            lines.extend(_metric_line(row) for row in state.get("metrics", []) if
                                         row["value"] is not None and row["code"] in {"net_profit", "roe", "bvps", "pe", "pb"})
                            if state.get("valuation_status") != "AVAILABLE":
                                lines.append("Chưa đủ đầu vào định giá đã nghiệm thu.")
                        lines.extend(sorted(set(report["source_refs"] + second["source_refs"])))
                else:
                    lines = [symbol, *(f"{key} · {value}" for key, value in report["analysis"].items()),
                             *report["source_refs"]]
    else:
        lines = [HELP]
    return Notice("assistant_reply", "Công bố công khai và phân tích cục bộ", now, "LOCAL", "\n".join(lines))


def poll_once(client, telegram, owner, settings, now, history, menu=None, *, worker=None):
    menu = Menu() if menu is None else menu
    scope = sha256(telegram.token.encode()).hexdigest()
    logger.debug("POLLING_STARTED scope=%s", scope[:12])
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS assistant_poll(scope TEXT PRIMARY KEY, next_id INTEGER, last_reply REAL)")
        cursor = db.execute("SELECT next_id FROM assistant_poll WHERE scope=?", (scope,)).fetchone()
    offset = cursor[0] if cursor else None
    updates = client.get_updates(offset)
    if menu.live_clock:
        now = datetime.now(timezone.utc)
    logger.debug("GET_UPDATES_OK offset=%s count=%d", offset, len(updates))

    if not updates:
        logger.debug("UPDATES_RECEIVED count=0")
        return 0

    logger.info("UPDATES_RECEIVED count=%d", len(updates))
    delivered = 0
    for update in sorted(updates, key=lambda item: item["update_id"]):
        ident = update["update_id"]
        callback = authorized_callback(update, telegram.chat_id, owner)
        route = menu.route(callback[1], now) if callback else None
        pending, question_expired = menu.question_state(now)
        text, reason = authorized(update, telegram.chat_id, owner, now)
        if text and text.split(maxsplit=1)[0] not in COMMANDS and (not pending or text.startswith("/")):
            text = None
            reason = "NOT_COMMAND"
        if text and question_expired and text.split(maxsplit=1)[0] not in COMMANDS:
            route = ("recover", ("stock", "ai", pending, None))
            text = None

        action = route[0] if route else None
        heavy = action in {"run", "confirm", "result", "sources"} or (
            action == "stock" and (route[1] == "valuation" or route[1] == "compare" and route[3])
        ) or (text and text.split(maxsplit=1)[0] not in {"/start", "/menu"} and
              text.strip()[1:] not in STOCK_FEATURES)
        busy = bool(worker and heavy and not worker.available())
        with closing(sqlite3.connect(history)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("SELECT next_id,last_reply FROM assistant_poll WHERE scope=?", (scope,)).fetchone()
            if cursor and ident < cursor[0]:
                logger.debug("OFFSET_SKIP update_id=%d next_id=%d", ident, cursor[0])
                continue
            reply = bool((text or route) and action != "used" and not busy and
                         (not cursor or now.timestamp() - cursor[1] >= 6))
            db.execute("INSERT OR REPLACE INTO assistant_poll VALUES (?,?,?)",
                       (scope, ident + 1, max(now.timestamp(), cursor[1] if cursor else 0)
                        if reply else (cursor[1] if cursor else 0)))
        logger.debug("OFFSET_UPDATED update_id=%d next_id=%d reply=%s", ident, ident + 1, reply)
        ack_ok = True
        if callback:
            feedback = None
            if action == "used":
                logger.info("CALLBACK_ALREADY_USED update_id=%d", ident)
                feedback = "Xác nhận này đã được sử dụng."
            elif action == "confirmation_expired":
                logger.info("GEMINI_CONFIRMATION_EXPIRED update_id=%d", ident)
                feedback = "Xác nhận Gemini đã hết hạn."
            elif busy:
                feedback = "Yêu cầu trước đang xử lý. Vui lòng thử lại."
            elif not route:
                feedback = "Nút này không hợp lệ."
            elif not reply:
                feedback = "Thử lại sau vài giây."
            elif heavy and worker:
                feedback = "Đang xử lý yêu cầu…"
            try:
                client.answer_callback(callback[0], feedback)
                logger.info("CALLBACK_ACKNOWLEDGED update_id=%d", ident)
            except TelegramError as error:
                ack_ok = False
                logger.warning("CALLBACK_ACK_FAILED update_id=%d code=%s", ident, error.code)

        if not reply:
            if reason:
                logger.info("MESSAGE_REJECTED update_id=%d reason=%s", ident, reason)
            else:
                logger.info("MESSAGE_REJECTED update_id=%d reason=rate_limit", ident)
            continue

        if action == "confirm" and not ack_ok:
            continue
        revision = menu.accept(callback[1] if callback else None, route, now) if route else menu.accept(
            None, ("home",) if text.split(maxsplit=1)[0] in {"/start", "/menu"} else ("question",), now
        )
        if revision is None:
            logger.info("GEMINI_CONFIRMATION_EXPIRED update_id=%d", ident)
            route = ("confirmation_expired",)
        arguments = (telegram, settings, history, menu, now, ident, f"{scope[:12]}:{ident}", route, text, pending, revision)
        if heavy and worker:
            worker.submit(*arguments)
        else:
            delivered += _reply_update(*arguments)
    return delivered


class ReplyWorker:
    def __init__(self, executor):
        self.executor = executor
        self.future = None

    def available(self):
        if self.future is None:
            return True
        if not self.future.done():
            return False
        try:
            self.future.result()
        except TelegramError as error:
            logger.warning("TELEGRAM_API_ERROR code=%s uncertain=%s", error.code, error.uncertain)
        except Exception as error:
            logger.error("ASSISTANT_REPLY_FAILED type=%s", type(error).__name__)
        self.future = None
        return True

    def submit(self, *arguments):
        self.future = self.executor.submit(_reply_update, *arguments)


def _reply_update(telegram, settings, history, menu, now, ident, key, route, text, pending, revision):
    logger.info("MESSAGE_ACCEPTED update_id=%d", ident)
    try:
        command = "callback" if route else text.split(maxsplit=1)[0]
        logger.debug("COMMAND_PARSED update_id=%d command=%s", ident, command if route or command in COMMANDS else "question")
        if route:
            content = menu.handle(route, settings, now, revision=revision)
        elif command in {"/start", "/menu"}:
            content = menu.home(now)
        elif command[1:] in STOCK_FEATURES and text.strip() == command:
            content = menu.select(settings, command[1:], now)
        elif command == "/ai":
            parts = text.split(maxsplit=2)
            _, entries = list_watchlist(settings)
            content = (menu.ai(settings, parts[1].upper(), parts[2] if len(parts)>2 else None, now, revision=revision)
                       if len(parts)>1 and parts[1].upper() in {e.symbol for e in entries if e.enabled}
                       else menu.select(settings, "ai", now))
        elif command not in COMMANDS:
            command = "question"
            content = menu.ai(settings, pending, text, now, revision=revision)
        else:
            content = dispatch(text, settings, now)
            parts = text.split()
            if (command in {"/analysis","/financial","/valuation"} and len(parts)>1
                    and isinstance(content,Notice) and content.content != HELP):
                days = int(parts[2]) if len(parts) > 2 and parts[2].isascii() and parts[2].isdigit() else None
                content = menu.evaluation_page(content,command[1:],parts[1].upper(),now,days=days)
        options = {}
        if isinstance(content, Page):
            options["reply_markup"] = content.markup
            content = content.content
        if isinstance(content, argparse.Namespace):
            logger.info("COMMAND_EXECUTED update_id=%d command=%s kind=chart", ident, command)
            report, figure, caption, _ = build(content, settings)
            png = png_bytes(figure)
            logger.debug("CHART_GENERATED update_id=%d bytes=%d", ident, len(png))
            result = send_chart(telegram, history, report, png, caption,
                                kind="stock_chart", event_key=key, **options)
        elif content:
            logger.info("COMMAND_EXECUTED update_id=%d command=%s kind=message", ident, command)
            result = send_notice(telegram, history, content, event_key=key, **options)
        else:
            logger.debug("COMMAND_EMPTY update_id=%d command=%s", ident, command)
            return 0
        return int(result == "sent")
    except ValueError:
        logger.warning("COMMAND_ERROR update_id=%d", ident)
        send_notice(telegram, history, Notice("assistant_reply", "LOCAL", now, "NO_DATA",
                                             "Dữ liệu hoặc tham số chưa đủ cho yêu cầu."), event_key=key)
    return 0


def _private_settings():
    telegram = load_telegram_settings()
    require_telegram(telegram, recipient=True)
    if telegram.chat_id is None or telegram.chat_id <= 0:
        raise ValueError("Telegram Assistant cần private chat cá nhân")

    owner = os.getenv("TELEGRAM_ASSISTANT_USER_ID") or telegram.assistant_user_id
    if owner is None:
        owner = telegram.chat_id
        logger.warning("TELEGRAM_ASSISTANT_USER_ID not configured; falling back to TELEGRAM_CHAT_ID=%s", owner)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(owner)) or int(owner) >= 2**63:
        raise ValueError("Thiếu hoặc sai TELEGRAM_ASSISTANT_USER_ID")
    return telegram, int(owner)


def run_assistant(settings, *, should_stop=None, on_ready=None):
    telegram, owner = _private_settings()

    client = TelegramClient(telegram.token)
    history = settings.database.with_suffix(".telegram.sqlite3")
    logger.info("POLLING_STARTED chat_id=%s owner_id=%s", telegram.chat_id, owner)
    from ..windows_app import app_lock
    with app_lock("telegram-assistant"), ThreadPoolExecutor(max_workers=1) as executor:
        menu = Menu(live_clock=True)
        worker = ReplyWorker(executor)
        if on_ready is not None:
            on_ready()
        while should_stop is None or not should_stop():
            delay = 6
            try:
                worker.available()
                delivered = poll_once(client, telegram, owner, settings, datetime.now(timezone.utc), history, menu,
                                      worker=worker if should_stop is not None else None)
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
    modes.add_argument("--register-menu", action="store_true")
    parser.add_argument("--approved", action="store_true", help="Approve the Telegram command registration")
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    try:
        load_runtime()
        if args.register_menu:
            if not args.approved or args.watch:
                raise ValueError("Đăng ký menu cần --approved và chỉ chạy một lần")
            telegram, _ = _private_settings()
            TelegramClient(telegram.token).set_private_commands(telegram.chat_id, command_list())
            print("TELEGRAM_MENU_REGISTERED")
            return 0
        if args.preview is not None:
            if args.watch:
                raise ValueError("Chế độ xem trước chỉ chạy một lần")
            content = dispatch(args.preview, settings, datetime.now(timezone.utc))
            if isinstance(content, Page):
                import json

                print(format_html_notice(content.content))
                print(json.dumps([[button["text"] for button in row]
                                  for row in content.markup["inline_keyboard"]], ensure_ascii=False))
                return 0
            print(format_html_notice(content) if isinstance(content, Notice) else
                  "Lệnh biểu đồ hợp lệ" if content else HELP)
            return 0
        run_assistant(settings, should_stop=(lambda: False) if args.watch else None)
        return 0
    except KeyboardInterrupt:
        return 0
    except (TelegramError, ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
