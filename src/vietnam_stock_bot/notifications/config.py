"""Read Telegram configuration from the local .env without exposing credentials."""

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..credentials import read_env
from ..settings import PROJECT_ROOT

TOKEN_PATTERN = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{10,128}")
KEYS = {"TELEGRAM_ENABLED", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ASSISTANT_USER_ID"}


@dataclass(frozen=True)
class TelegramSettings:
    enabled: bool
    token: str = field(repr=False)
    chat_id: int | None = field(repr=False)
    assistant_user_id: int | None = field(default=None, repr=False)

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "token_configured": bool(self.token),
            "chat_id_configured": self.chat_id is not None,
            "assistant_user_id_configured": self.assistant_user_id is not None,
        }


def load_telegram_settings(path: Path = PROJECT_ROOT / ".env") -> TelegramSettings:
    values = read_env(path, KEYS)
    enabled = values.get("TELEGRAM_ENABLED", "false").lower()
    if enabled not in {"true", "false"}:
        raise ValueError("TELEGRAM_ENABLED must be true or false")
    token = values.get("TELEGRAM_BOT_TOKEN", "")
    if token and not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("Invalid Telegram Bot Token format")
    chat = values.get("TELEGRAM_CHAT_ID", "")
    if chat and (not re.fullmatch(r"-?[1-9][0-9]{0,18}", chat) or abs(int(chat)) >= 2**63):
        raise ValueError("Invalid Telegram Chat ID format")
    assistant = values.get("TELEGRAM_ASSISTANT_USER_ID", "")
    if assistant and (not re.fullmatch(r"[1-9][0-9]{0,18}", assistant) or int(assistant) >= 2**63):
        raise ValueError("Invalid Telegram Assistant User ID format")
    return TelegramSettings(enabled == "true", token, int(chat) if chat else None,
                            int(assistant) if assistant else None)
