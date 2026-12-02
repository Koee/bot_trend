"""Restricted client for the official Telegram Bot API."""

import http.client
import json
import logging
import ssl
import time
from uuid import uuid4

from .config import TOKEN_PATTERN

HOST = "api.telegram.org"
MAX_RESPONSE = 2_000_000
MAX_RETRY_DELAY = 10
MAX_PHOTO_BYTES = 10_000_000

logger = logging.getLogger("vietnam_stock_bot.telegram")


class TelegramError(RuntimeError):
    def __init__(self, code: str, *, retry_after: int | None = None, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.uncertain = uncertain


class TelegramClient:
    def __init__(self, token: str, *, timeout: float = 8):
        if not TOKEN_PATTERN.fullmatch(token):
            raise ValueError("Invalid Telegram Bot Token format")
        self._token = token
        self._timeout = timeout

    def _request(self, method: str, payload: dict | tuple[bytes, str]) -> tuple[int, bytes]:
        if isinstance(payload, tuple):
            body, content_type = payload
        else:
            body, content_type = json.dumps(payload).encode("utf-8"), "application/json"
        connection = http.client.HTTPSConnection(
            HOST, timeout=min(self._timeout, 2) if method == "answerCallbackQuery" else self._timeout,
            context=ssl.create_default_context(),
        )
        try:
            connection.request(
                "POST", f"/bot{self._token}/{method}", body=body,
                headers={"Content-Type": content_type},
            )
            response = connection.getresponse()
            return response.status, response.read(MAX_RESPONSE + 1)
        finally:
            connection.close()

    def _call(self, method: str, payload: dict | tuple[bytes, str]):
        for attempt in range(2):
            try:
                status, body = self._request(method, payload)
            except (OSError, ValueError, http.client.HTTPException):
                raise TelegramError("TRANSPORT_ERROR", uncertain=True) from None

            if status == 401:
                raise TelegramError("AUTHENTICATION_FAILED")
            if status == 403:
                raise TelegramError("PERMISSION_DENIED")

            data = {}
            if len(body) <= MAX_RESPONSE:
                try:
                    parsed = json.loads(body)
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(parsed, dict):
                        data = parsed

            api_code = data.get("error_code") if data.get("ok") is False else None
            if status == 429 or (status == 200 and api_code == 429):
                parameters = data.get("parameters")
                delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if type(delay) is not int or delay <= 0:
                    delay = None
                if method != "answerCallbackQuery" and attempt == 0 and delay is not None and delay <= MAX_RETRY_DELAY:
                    time.sleep(delay)
                    continue
                raise TelegramError("RATE_LIMITED", retry_after=delay)
            if status == 200 and data.get("ok") is True and "result" in data:
                return data["result"]
            if status == 200 and api_code in (401, 403):
                raise TelegramError("AUTHENTICATION_FAILED" if api_code == 401 else "PERMISSION_DENIED")
            if not 200 <= status < 300:
                raise TelegramError(f"HTTP_{status}", uncertain=status >= 500 or status == 408)
            raise TelegramError("INVALID_RESPONSE", uncertain=True)
        raise AssertionError("Invalid Telegram retry state")

    def _log_error(self, method: str, error: TelegramError) -> None:
        logger.warning("TELEGRAM_API_ERROR method=%s code=%s uncertain=%s retry_after=%s",
                       method, error.code, error.uncertain, error.retry_after)

    def check_connection(self) -> None:
        result = self._call("getMe", {})
        if not isinstance(result, dict) or result.get("is_bot") is not True:
            raise TelegramError("INVALID_RESPONSE")

    def find_chat_ids(self, code: str) -> list[int]:
        result = self._call("getUpdates", {"limit": 100, "timeout": 0})
        if not isinstance(result, list):
            raise TelegramError("INVALID_RESPONSE")
        ids = set()
        for update in result:
            message = update.get("message") if isinstance(update, dict) else None
            chat = message.get("chat") if isinstance(message, dict) and message.get("text") == code else None
            if isinstance(chat, dict) and chat.get("type") == "private" and type(chat.get("id")) is int:
                ids.add(chat["id"])
        return sorted(ids)

    def get_updates(self, offset=None):
        payload = {"limit": 25, "timeout": 0, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload)
        if not isinstance(result, list) or any(not isinstance(row, dict)
                or type(row.get("update_id")) is not int or row["update_id"] < 0 for row in result):
            raise TelegramError("INVALID_RESPONSE")
        logger.debug("GET_UPDATES_OK count=%d offset=%s", len(result), payload.get("offset"))
        return result

    def set_private_commands(self, chat_id, commands):
        if type(chat_id) is not int or chat_id <= 0:
            raise ValueError("Private chat required")
        if self._call("setMyCommands", {"scope": {"type": "chat", "chat_id": chat_id},
                                       "commands": commands}) is not True:
            raise TelegramError("INVALID_RESPONSE")

    def answer_callback(self, ident, text=None):
        payload = {"callback_query_id": ident}
        if text:
            payload["text"] = text
        if self._call("answerCallbackQuery", payload) is not True:
            raise TelegramError("INVALID_RESPONSE")

    def send_message(self, chat_id: int, text: str, *, parse_mode: str | None = None, reply_markup=None) -> None:
        payload = {"chat_id": chat_id, "text": text}
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = self._call("sendMessage", payload)
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise TelegramError("INVALID_RESPONSE", uncertain=True)
        logger.debug("SEND_MESSAGE_OK chat_id=%s message_id=%s", chat_id, result.get("message_id"))

    def send_photo(self, chat_id: int, png: bytes, caption: str, *, reply_markup=None) -> None:
        boundary = uuid4().hex
        parts = []
        fields = [("chat_id", str(chat_id)), ("caption", caption), ("parse_mode", "HTML")]
        if reply_markup is not None:
            fields.append(("reply_markup", json.dumps(reply_markup)))
        for name, value in fields:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                         .encode("ascii") + value.encode("utf-8") + b"\r\n")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
            'Content-Type: image/png\r\n\r\n'.encode("ascii") + png + f"\r\n--{boundary}--\r\n".encode("ascii")
        )
        result = self._call("sendPhoto", (b"".join(parts), f"multipart/form-data; boundary={boundary}"))
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise TelegramError("INVALID_RESPONSE", uncertain=True)
        logger.debug("SEND_PHOTO_OK chat_id=%s message_id=%s", chat_id, result.get("message_id"))
