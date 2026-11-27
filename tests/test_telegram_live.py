"""Regression tests for Telegram LIVE command polling flow.

Covers: Update → Authentication → Command Parser → Chart Engine → sendMessage/sendPhoto.
All tests use mocks; no real Telegram API, Gemini, or network calls.
"""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from vietnam_stock_bot.notifications import assistant as assistant_module
from vietnam_stock_bot.notifications.assistant import (
    COMMANDS, HELP, authorized, dispatch, poll_once,
)
from vietnam_stock_bot.notifications.config import TelegramSettings, load_telegram_settings
from vietnam_stock_bot.notifications.service import send_chart, send_notice
from vietnam_stock_bot.notifications.telegram import TelegramClient, TelegramError
from vietnam_stock_bot.settings import WatchEntry, PROJECT_ROOT, load_settings

TOKEN = "123456789:fixture_private_token"
CHAT = 123_456
OWNER = 123_456
NOW = datetime(2026, 11, 27, 8, 0, 0, tzinfo=timezone.utc)
SETTINGS = TelegramSettings(True, TOKEN, CHAT, OWNER)


def make_update(update_id, text, chat_id=CHAT, from_id=OWNER, date=None, chat_type="private",
                is_bot=False, forward_origin=False, sender_chat=False):
    if date is None:
        date = int(NOW.timestamp())
    msg = {
        "message_id": update_id,
        "date": date,
        "text": text,
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": from_id, "is_bot": is_bot, "first_name": "Test"},
    }
    if forward_origin:
        msg["forward_origin"] = {"type": "user", "sender_user": {"id": 999}}
    if sender_chat:
        msg["sender_chat"] = {"id": -100, "type": "channel"}
    return {"update_id": update_id, "message": msg}


def response_ok(result):
    return json.dumps({"ok": True, "result": result}).encode()


class FakeClient:
    def __init__(self, updates=None, error=None):
        self.updates = updates or []
        self.error = error
        self.calls = []

    def get_updates(self, offset=None):
        self.calls.append(("getUpdates", offset))
        if self.error:
            raise self.error
        return self.updates

    def send_message(self, chat_id, text, *, parse_mode=None):
        self.calls.append(("sendMessage", chat_id, text[:80]))
        return {"message_id": 1}

    def send_photo(self, chat_id, png, caption):
        self.calls.append(("sendPhoto", chat_id, len(png), caption[:80]))
        return {"message_id": 2}


def make_settings_with_db(tmp_path, watchlist_entries=None):
    app_toml = tmp_path / "application.toml"
    app_toml.write_text(
        '[application]\n'
        'database = "../data/test.sqlite3"\n'
        'watchlist = "watchlist.yaml"\n'
        'timezone = "Asia/Ho_Chi_Minh"\n'
        'TRADING_ENABLED = false\n'
        'log_level = "DEBUG"\n'
        '\n[providers]\n'
        'dnse = false\n'
        'ssi = false\n'
        'vnstock = false\n'
        '\n[monitoring]\n'
        'analysis_window_days = 7\n'
        'history_lookback_sessions = 200\n'
        'closed_candles_only = true\n'
        'auto_update_enabled = true\n',
        encoding="utf-8",
    )
    if watchlist_entries is not None:
        wl = tmp_path / "watchlist.yaml"
        lines = ["watchlist:\n"]
        for entry in watchlist_entries:
            lines.append(f"  {entry.group}:\n")
            lines.append(f"    - {entry.symbol}\n")
        wl.write_text("".join(lines), encoding="utf-8")
    return app_toml


# ---------------------------------------------------------------------------
# authorized() tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("/chart FPT 30", ("/chart FPT 30", None)),
    ("/watchlist", ("/watchlist", None)),
    ("/ai_status", ("/ai_status", None)),
    ("/market", ("/market", None)),
    ("/risk", ("/risk", None)),
    ("hello", ("hello", None)),
    ("", (None, "INVALID_TEXT")),
])
def test_authorized_valid_and_invalid(text, expected):
    update = make_update(1, text)
    result = authorized(update, CHAT, OWNER, NOW)
    assert result == expected, f"For text={text!r}: got {result}, expected {expected}"


def test_authorized_rejects_group_chat():
    update = make_update(1, "/chart FPT 30", chat_type="group")
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "NOT_PRIVATE_CHAT"


def test_authorized_rejects_chat_id_mismatch():
    update = make_update(1, "/chart FPT 30", chat_id=999)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "CHAT_ID_MISMATCH"


def test_authorized_rejects_actor_id_mismatch():
    update = make_update(1, "/chart FPT 30", from_id=999)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "ACTOR_ID_MISMATCH"


# ---------------------------------------------------------------------------
# dispatch() tests for all commands
# ---------------------------------------------------------------------------

ENABLED_ENTRIES = [
    WatchEntry("FPT", "HOSE", "technology", True),
    WatchEntry("ACB", "HOSE", "banking", True),
    WatchEntry("HPG", "HOSE", "steel", True),
]


def _tmp_settings(tmp_path, entries):
    toml_path = make_settings_with_db(tmp_path, entries)
    return load_settings(toml_path)


def test_dispatch_watchlist(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/watchlist", settings, NOW)
    assert isinstance(result, assistant_module.Notice)
    assert result.kind == "watchlist_summary"


def test_dispatch_ai_status(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/ai_status", settings, NOW)
    assert isinstance(result, assistant_module.Notice)
    assert "Gemini" in result.content


def test_dispatch_market(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/market", settings, NOW)
    assert isinstance(result, assistant_module.Notice)


def test_dispatch_risk(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/risk", settings, NOW)
    assert isinstance(result, assistant_module.Notice)
    assert "DNSE" in result.content


def test_dispatch_chart_returns_namespace(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/chart FPT 30", settings, NOW)
    import argparse
    assert isinstance(result, argparse.Namespace)
    assert result.symbol == "FPT"
    assert result.days == 30


# ---------------------------------------------------------------------------
# poll_once() end-to-end tests
# ---------------------------------------------------------------------------

@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test_assistant.sqlite3"


def test_poll_once_no_updates(db_path):
    client = FakeClient(updates=[])
    settings = _tmp_settings(db_path.parent, ENABLED_ENTRIES)
    delivered = poll_once(client, SETTINGS, OWNER, settings, NOW, db_path)
    assert delivered == 0
    assert len(client.calls) == 1
    assert client.calls[0][0] == "getUpdates"


def test_poll_once_message_rejected_group_chat(db_path):
    update = make_update(1, "/chart FPT 30", chat_type="group")
    client = FakeClient(updates=[update])
    settings = _tmp_settings(db_path.parent, ENABLED_ENTRIES)
    delivered = poll_once(client, SETTINGS, OWNER, settings, NOW, db_path)
    assert delivered == 0
    send_calls = [c for c in client.calls if c[0] in ("sendMessage", "sendPhoto")]
    assert len(send_calls) == 0


def test_poll_once_chat_id_mismatch(db_path):
    update = make_update(1, "/chart FPT 30", chat_id=999)
    client = FakeClient(updates=[update])
    settings = _tmp_settings(db_path.parent, ENABLED_ENTRIES)
    delivered = poll_once(client, SETTINGS, OWNER, settings, NOW, db_path)
    assert delivered == 0
    send_calls = [c for c in client.calls if c[0] in ("sendMessage", "sendPhoto")]
    assert len(send_calls) == 0


def test_poll_once_offset_advances(db_path, monkeypatch):
    """Second poll should skip updates already processed."""
    update1 = make_update(10, "/watchlist")
    update2 = make_update(20, "/chart FPT 30")
    client = FakeClient(updates=[update1, update2])
    settings = _tmp_settings(db_path.parent, ENABLED_ENTRIES)

    # Mock send_notice and send_chart to avoid real Telegram API calls
    sent = []
    monkeypatch.setattr(assistant_module, "send_notice",
                        lambda *a, **k: sent.append(("notice", a, k)) or "sent")
    monkeypatch.setattr(assistant_module, "send_chart",
                        lambda *a, **k: sent.append(("chart", a, k)) or "sent")

    delivered1 = poll_once(client, SETTINGS, OWNER, settings, NOW, db_path)
    delivered2 = poll_once(client, SETTINGS, OWNER, settings, NOW, db_path)
    assert delivered2 == 0


# ---------------------------------------------------------------------------
# TelegramSettings status() includes assistant_user_id
# ---------------------------------------------------------------------------

def test_settings_status_includes_assistant_user_id():
    settings = TelegramSettings(True, TOKEN, CHAT, OWNER)
    status = settings.status()
    assert status["assistant_user_id_configured"] is True
    assert status["chat_id_configured"] is True
    assert status["token_configured"] is True
    assert status["enabled"] is True

    settings_no_owner = TelegramSettings(True, TOKEN, CHAT, None)
    status = settings_no_owner.status()
    assert status["assistant_user_id_configured"] is False


def test_dispatch_help_for_unknown(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/unknown", settings, NOW)
    assert result is None


def test_dispatch_invalid_chart_args(tmp_path):
    settings = _tmp_settings(tmp_path, ENABLED_ENTRIES)
    result = dispatch("/chart FPT", settings, NOW)
    assert isinstance(result, assistant_module.Notice)
    update = make_update(1, "/chart FPT 30", from_id=999)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "ACTOR_ID_MISMATCH"


def test_authorized_rejects_bot_actor():
    update = make_update(1, "/chart FPT 30", is_bot=True)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "ACTOR_IS_BOT"


def test_authorized_rejects_forwarded_message():
    update = make_update(1, "/chart FPT 30", forward_origin=True)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "FORWARDED_MESSAGE"


def test_authorized_rejects_sender_chat():
    update = make_update(1, "/chart FPT 30", sender_chat=True)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert reason == "SENDER_CHAT"


def test_authorized_rejects_old_message():
    old_date = int(NOW.timestamp()) - 200
    update = make_update(1, "/chart FPT 30", date=old_date)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert "DATE_TOO_OLD" in reason


def test_authorized_rejects_future_message():
    future_date = int(NOW.timestamp()) + 200
    update = make_update(1, "/chart FPT 30", date=future_date)
    text, reason = authorized(update, CHAT, OWNER, NOW)
    assert text is None
    assert "DATE_TOO_OLD" in reason