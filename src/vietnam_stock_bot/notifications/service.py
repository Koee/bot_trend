"""Send approved notification types with durable deduplication."""

import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path

from ..history import MARKET_TZ
from .config import TelegramSettings
from .formatter import DELIVERABLE, Notice, format_html_notice
from .history import MIN_INTERVAL, finish, reserve
from .telegram import MAX_PHOTO_BYTES, TelegramClient, TelegramError

logger = logging.getLogger("vietnam_stock_bot.service")


def require_telegram(settings: TelegramSettings, *, recipient: bool = False) -> None:
    if not settings.enabled:
        raise ValueError("Telegram is disabled")
    if not settings.token:
        raise ValueError("Telegram Bot Token is missing")
    if recipient and settings.chat_id is None:
        raise ValueError("Telegram Chat ID is missing")


def recipient_key(chat_id: int) -> str:
    return hashlib.sha256(str(chat_id).encode("ascii")).hexdigest()


def send_notice(
    settings: TelegramSettings, path: Path, notice: Notice, *, event_key: str | None = None, reply_markup=None,
) -> str:
    require_telegram(settings, recipient=True)
    if notice.kind not in DELIVERABLE:
        raise ValueError("Notification type is template-only")
    if notice.kind == "assistant_reply" and (event_key is None or notice.data_status not in {"LOCAL", "NO_DATA"}):
        raise ValueError("Assistant replies require a local command event")
    if notice.kind == "market_overview" and (notice.source, notice.data_status) != ("MOCK", "MOCK"):
        raise ValueError("Only MOCK market overview may be delivered")
    if notice.kind == "daily_summary" and (notice.source, notice.data_status) != ("MOCK", "MOCK"):
        raise ValueError("Only MOCK daily reports may be delivered")
    if notice.kind == "local_market_digest" and (
        (notice.source, notice.data_status) != ("LOCAL", "LOCAL") or not event_key
    ):
        raise ValueError("Local market digest requires a stable report event key")
    if notice.kind in {"data_quality", "provider_connection"} and (
        event_key is None or notice.source not in {"LOCAL", "MOCK"}
    ):
        raise ValueError("Monitoring alerts require a local transition event")
    message = format_html_notice(notice)
    day = notice.observed_at.astimezone(MARKET_TZ).date().isoformat()
    options = {"reply_markup": reply_markup} if reply_markup else {}
    return _deliver(settings, path, notice.kind, event_key if event_key is not None else day,
                    lambda client, chat: client.send_message(chat, message, parse_mode="HTML", **options))


def send_chart(settings: TelegramSettings, path: Path, report: dict, png: bytes, caption: str,
               *, kind: str, event_key: str, reply_markup=None) -> str:
    require_telegram(settings, recipient=True)
    if (kind not in {"stock_chart", "backtest_chart", "trade_chart"} or report.get("source") != "MOCK"
            or report.get("data_status", report.get("status")) not in {"MOCK", "INCOMPLETE"}):
        raise ValueError("Only eligible MOCK charts may be delivered")
    if (not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) > MAX_PHOTO_BYTES
            or len(png) < 24 or png[12:16] != b"IHDR"):
        raise ValueError("Invalid PNG size or header")
    width, height = (int.from_bytes(png[start:start + 4], "big") for start in (16, 20))
    if not min(width, height) or width + height > 10000 or max(width, height) > 20 * min(width, height):
        raise ValueError("Invalid Telegram photo dimensions")
    options = {"reply_markup": reply_markup} if reply_markup else {}
    return _deliver(settings, path, kind, event_key, lambda client, chat: client.send_photo(chat, png, caption, **options))


def _deliver(settings, path, kind, event_key, send):
    recipient = recipient_key(settings.chat_id)
    key = f"{kind}:{event_key}"
    now = datetime.now(timezone.utc).timestamp()
    result = reserve(path, recipient, key, kind, now)
    if result != "reserved":
        return result

    try:
        logger.debug("SEND_ATTEMPT kind=%s event_key=%s chat_id=%s", kind, event_key, settings.chat_id)
        send(TelegramClient(settings.token), settings.chat_id)
    except TelegramError as error:
        status = "unknown" if error.uncertain else "rejected"
        delay = max(MIN_INTERVAL, min(error.retry_after or 0, 2**52))
        retry_at = datetime.now(timezone.utc).timestamp() + delay
        finish(path, recipient, key, status, error.code, retry_at)
        raise
    finish(path, recipient, key, "sent", None, datetime.now(timezone.utc).timestamp() + MIN_INTERVAL)
    logger.debug("SEND_OK kind=%s event_key=%s", kind, event_key)
    return "sent"
