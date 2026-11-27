"""Offline Telegram configuration, transport, and notification tests."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from vietnam_stock_bot.notifications import cli, config, service, telegram
from vietnam_stock_bot.notifications.formatter import Notice, format_notice, mock_market_notice
from vietnam_stock_bot.notifications.history import history_summary
from vietnam_stock_bot.settings import PROJECT_ROOT

TOKEN = "123456789:fixture_private_token"
CHAT = 123_456
SETTINGS = config.TelegramSettings(True, TOKEN, CHAT, None)
NOW = datetime(2026, 11, 27, 8, tzinfo=timezone.utc)
TEST = Notice("test", "LOCAL", NOW, "TEST", "Tin thử nghiệm.")


@pytest.fixture
def folder():
    path = PROJECT_ROOT / "tests" / f"telegram-test-{uuid4().hex}"
    path.mkdir()
    try:
        yield path
    finally:
        for file in path.iterdir():
            file.unlink()
        path.rmdir()


def response(**values):
    return json.dumps(values).encode()


def test_config_loads_only_telegram_fields_and_redacts_credentials(folder):
    path = folder / ".env.fixture"
    path.write_text(
        f'TELEGRAM_ENABLED=true\nTELEGRAM_BOT_TOKEN="{TOKEN}"\nTELEGRAM_CHAT_ID={CHAT}\n'
        'DNSE_API_KEY="ignored malformed unrelated value\n', encoding="utf-8",
    )
    settings = config.load_telegram_settings(path)
    assert settings == SETTINGS
    assert settings.status() == {"enabled": True, "token_configured": True, "chat_id_configured": True, "assistant_user_id_configured": False}
    assert TOKEN not in repr(settings) and str(CHAT) not in repr(settings)
    assert not config.load_telegram_settings(folder / "missing.env").enabled


@pytest.mark.parametrize(("settings", "message"), [
    (config.TelegramSettings(False, TOKEN, CHAT, None), "disabled"),
    (config.TelegramSettings(True, "", CHAT, None), "Token is missing"),
    (config.TelegramSettings(True, TOKEN, None, None), "Chat ID is missing"),
])
def test_send_requires_enable_token_and_recipient(settings, message, folder, monkeypatch):
    monkeypatch.setattr(telegram.TelegramClient, "_request", lambda *_: pytest.fail("Unexpected HTTP"))
    db = folder / "history.sqlite3"
    with pytest.raises(ValueError, match=message):
        service.send_notice(settings, db, TEST)
    assert not db.exists()


def test_notification_history_dedup_and_rate_limit(folder, monkeypatch):
    db = folder / "history.sqlite3"
    calls = []

    def request(self, method, payload):
        calls.append((method, payload))
        return 200, response(ok=True, result={"message_id": 7})

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    assert service.send_notice(SETTINGS, db, TEST) == "sent"
    assert service.send_notice(SETTINGS, db, TEST) == "duplicate"
    health = Notice("system_health", "LOCAL", NOW, "CONTRACT_BLOCKED", "Trading disabled.")
    assert service.send_notice(SETTINGS, db, health) == "rate_limited"
    assert len(calls) == 1 and calls[0][0] == "sendMessage"
    assert calls[0][1]["chat_id"] == CHAT
    assert history_summary(db) == {"sent": 1}
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT * FROM notification_history").fetchone()
        assert TOKEN not in repr(row) and str(CHAT) not in row
        assert "Tin thử nghiệm." not in row


@pytest.mark.parametrize(("status", "code"), [(401, "AUTHENTICATION_FAILED"), (403, "PERMISSION_DENIED")])
def test_auth_and_permission_errors_are_sanitized(monkeypatch, status, code):
    calls = []

    def request(*args):
        calls.append(args)
        return status, response(ok=False, description=TOKEN)

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    with pytest.raises(telegram.TelegramError, match=code) as error:
        telegram.TelegramClient(TOKEN).send_message(CHAT, "test")
    assert not error.value.uncertain and len(calls) == 1
    assert TOKEN not in str(error.value)


def test_timeout_is_uncertain_and_not_retried_or_duplicated(folder, monkeypatch):
    db = folder / "history.sqlite3"
    calls = []

    def request(*args):
        calls.append(args)
        raise TimeoutError(TOKEN)

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    with pytest.raises(telegram.TelegramError, match="TRANSPORT_ERROR") as error:
        service.send_notice(SETTINGS, db, TEST)
    assert error.value.uncertain and error.value.__suppress_context__
    assert TOKEN not in str(error.value)
    assert service.send_notice(SETTINGS, db, TEST) == "duplicate"
    assert history_summary(db) == {"unknown": 1} and len(calls) == 1


@pytest.mark.parametrize(("delay", "max_calls", "waits"), [(2, 2, [2]), (30, 1, []), (None, 1, [])])
def test_rate_limit_retry_after_is_bounded(monkeypatch, delay, max_calls, waits):
    calls = []
    slept = []

    def request(*args):
        calls.append(args)
        return 429, response(ok=False, parameters={"retry_after": delay}, description=TOKEN)

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    monkeypatch.setattr(telegram.time, "sleep", slept.append)
    with pytest.raises(telegram.TelegramError, match="RATE_LIMITED") as error:
        telegram.TelegramClient(TOKEN).send_message(CHAT, "test")
    assert len(calls) == max_calls and slept == waits
    assert error.value.retry_after == delay and TOKEN not in str(error.value)


def test_explicit_throttle_can_retry_successfully(monkeypatch):
    replies = iter([
        (429, response(ok=False, parameters={"retry_after": 1})),
        (200, response(ok=True, result={"message_id": 7})),
    ])
    monkeypatch.setattr(telegram.TelegramClient, "_request", lambda *_: next(replies))
    monkeypatch.setattr(telegram.time, "sleep", lambda delay: None)
    telegram.TelegramClient(TOKEN).send_message(CHAT, "test")


def test_transport_uses_fixed_tls_host_and_never_follows_redirect(monkeypatch):
    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == "api.telegram.org" and timeout == 8 and context.check_hostname
        def request(self, method, path, *, body, headers):
            assert method == "POST" and path == f"/bot{TOKEN}/getMe"
            assert json.loads(body) == {}
        def getresponse(self):
            return self
        status = 302
        def read(self, size):
            return b""
        def close(self):
            pass

    monkeypatch.setattr(telegram.http.client, "HTTPSConnection", Connection)
    with pytest.raises(telegram.TelegramError, match="HTTP_302") as error:
        telegram.TelegramClient(TOKEN).check_connection()
    assert TOKEN not in str(error.value)


def test_get_chat_id_filters_setup_code_and_private_chats(monkeypatch, capsys):
    code = "setup-unique-code"
    updates = [
        {"message": {"text": code, "chat": {"type": "private", "id": CHAT}}},
        {"message": {"text": code, "chat": {"type": "group", "id": -12}}},
        {"message": {"text": "other", "chat": {"type": "private", "id": CHAT + 1}}},
    ]
    monkeypatch.setattr(cli, "load_telegram_settings", lambda: config.TelegramSettings(True, TOKEN, None, None))

    def request(self, method, payload):
        assert method == "getUpdates" and "offset" not in payload
        return 200, response(ok=True, result=updates)

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    assert cli.main(["get-chat-id", "--live", "--code", code]) == 0
    assert json.loads(capsys.readouterr().out) == {"chat_id": CHAT}


def test_connection_and_local_status_do_not_show_keys(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_telegram_settings", lambda: SETTINGS)

    def request(self, method, payload):
        assert method == "getMe"
        return 200, response(ok=True, result={"is_bot": True, "username": "fixture"})

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    assert cli.main(["check-config"]) == 0
    assert cli.main(["check-connection", "--live"]) == 0
    out = capsys.readouterr().out
    assert TOKEN not in out and str(CHAT) not in out


def test_live_confirmation_is_required_before_reading_config(monkeypatch):
    monkeypatch.setattr(cli, "load_telegram_settings", lambda: pytest.fail("Unexpected credential access"))
    with pytest.raises(SystemExit, match="2"):
        cli.main(["test-message"])


def test_vietnamese_formatter_and_mock_labeling():
    rows = [{"symbol": "FPT", "data_mode": "MOCK", "provider": "MOCK", "data_status": "MOCK",
             "latest_price_vnd": 100_000, "change_percent": 2, "volume_shares": 500}]
    text = format_notice(mock_market_notice(rows, NOW))
    assert "Tổng quan thị trường" in text and "MOCK" in text
    assert "FPT" in text and "100,000 VND" in text and "15:00:00 +0700" in text
    signal = Notice("BUY_SETUP", "MOCK", NOW, "INVALID", "Ví dụ.", symbol="FPT", reason="Giá thiếu.")
    assert "Lý do — Giá thiếu." in format_notice(signal)
    with pytest.raises(ValueError, match="requires MOCK"):
        mock_market_notice([rows[0] | {"data_mode": "LIVE"}], NOW)


@pytest.mark.parametrize("kind", ["BUY_SETUP", "SELL_WARNING", "breakout"])
def test_invalid_signals_are_template_only(folder, monkeypatch, kind):
    monkeypatch.setattr(telegram.TelegramClient, "_request", lambda *_: pytest.fail("Unexpected HTTP"))
    with pytest.raises(ValueError, match="template-only"):
        service.send_notice(SETTINGS, folder / "history.sqlite3", Notice(kind, "DNSE", NOW, "INVALID", "fixture"))
    assert not (folder / "history.sqlite3").exists()


@pytest.mark.parametrize(("command", "extra", "expected"), [
    ("market-summary", ["--mock"], ("MOCK", "FPT", "Dữ liệu mô phỏng")),
    ("watchlist-summary", [], ("BOT_TREND | WATCHLIST", "FPT", "Nguồn: YAML")),
    ("system-health", [], ("CONTRACT_BLOCKED", "Giao dịch tự động: TẮT")),
])
def test_cli_sends_only_offline_content_and_separate_history(
    folder, monkeypatch, capsys, command, extra, expected,
):
    monkeypatch.setattr(cli, "load_telegram_settings", lambda: SETTINGS)
    settings = folder / "application.toml"
    original = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    settings.write_text(
        original.replace("../data/vietnam_stock.sqlite3", "market.sqlite3"), encoding="utf-8",
    )
    (folder / "watchlist.yaml").write_text("watchlist:\n  tech:\n    - FPT\n", encoding="utf-8")
    calls = []

    def request(self, method, payload):
        assert method == "sendMessage" and payload["chat_id"] == CHAT
        assert payload["parse_mode"] == "HTML"
        text = payload["text"]
        assert all(marker in text for marker in expected)
        assert TOKEN not in text
        calls.append(payload)
        return 200, response(ok=True, result={"message_id": 1})

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    arguments = [command, "--live", *extra, "--config", str(settings)]
    assert cli.main(arguments) == cli.main(arguments) == 0
    assert cli.main(["status", "--config", str(settings)]) == 0
    output = capsys.readouterr().out
    assert TOKEN not in output and str(CHAT) not in output
    assert len(calls) == 1
    assert history_summary(folder / "market.telegram.sqlite3") == {"sent": 1}
    assert not (folder / "market.sqlite3").exists()


def test_watchlist_html_lists_seventeen_enabled_codes_in_phone_groups():
    from vietnam_stock_bot.notifications.formatter import format_html_notice, watchlist_notice
    from vietnam_stock_bot.settings import WatchEntry

    groups = {
        "banking": "ACB BID LPB MBB TCB VIB",
        "technology": "FPT", "aviation": "ACV SCS", "consumer": "MSN SAB VNM",
        "retail": "MWG", "automotive": "VEA", "building_materials": "BMP",
        "steel": "HPG", "conglomerate": "VIC",
    }
    entries = [WatchEntry(symbol, "HOSE", group, True) for group, symbols in groups.items()
               for symbol in symbols.split()]
    entries.append(WatchEntry("OLD", None, "other", False))
    html = format_html_notice(watchlist_notice(entries, "sqlite", NOW, trading_enabled=False))
    assert html.startswith("<b>📋 BOT_TREND | WATCHLIST</b>")
    assert "15:00 · 27/11/2026" in html
    assert "NGÂN HÀNG (6)</b>\nACB · BID · LPB\nMBB · TCB · VIB" in html
    assert "Tổng số mã: 17" in html and "Nguồn: SQLite" in html and "Trading: OFF" in html
    assert "OLD" not in html
    assert "Watchlist trống." in format_html_notice(watchlist_notice([], "yaml", NOW, trading_enabled=False))


def test_html_escaping_and_length_count_decoded_text():
    from html import unescape

    from vietnam_stock_bot.notifications.formatter import format_html_notice

    notice = Notice("technical_analysis", "DNSE <test>", NOW, "MOCK",
                    "x <y> & " + "📌&" * 5000, symbol="FPT<b>", reason="<ignored>")
    message = format_html_notice(notice)
    assert "<b>📈 BOT_TREND | TECHNICAL ANALYSIS</b>" in message
    assert "FPT&lt;b&gt;" in message and "x &lt;y&gt; &amp;" in message
    assert "Đã lược bớt" in message and "Nguồn: DNSE &lt;test&gt;" in message
    assert message.count("<b>") == message.count("</b>")
    decoded = unescape(message.replace("<b>", "").replace("</b>", ""))
    assert len(decoded.encode("utf-16-le")) // 2 <= 4096


def test_market_layout_formats_vnd_and_never_substitutes_missing_price():
    from datetime import date

    from vietnam_stock_bot.notifications.formatter import format_html_notice

    rows = [
        {"symbol": "FPT", "group": "technology", "data_mode": "MOCK", "provider": "MOCK",
         "data_status": "MOCK", "latest_price_vnd": 101000, "change_percent": 1.25},
        {"symbol": "VEA<&", "group": "automotive", "data_mode": "MOCK", "provider": "MOCK",
         "data_status": "NO_DATA", "latest_price_vnd": None, "change_percent": None},
    ]
    notice = mock_market_notice(
        rows, NOW, window=(date(2026, 11, 21), date(2026, 11, 27)),
        latest_session=date(2026, 11, 27),
    )
    html = format_html_notice(notice)
    assert "101.000 VND · +1,25%" in html
    assert "VEA&lt;&amp; — Chưa có dữ liệu" in html
    assert "Tăng 1" in html and "Thiếu dữ liệu: 1 mã" in html
    assert "21/11/2026 – 27/11/2026" in html and "Phiên đã đóng gần nhất: 27/11/2026" in html
    assert "Nguồn: MOCK" in html


@pytest.mark.parametrize(("kind", "extra"), [
    ("watchlist-summary", []), ("market-summary", ["--mock"]),
])
def test_cli_preview_does_not_read_credentials_or_send(folder, monkeypatch, capsys, kind, extra):
    config_path = folder / "application.toml"
    original = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    config_path.write_text(original.replace("../data/vietnam_stock.sqlite3", "market.sqlite3"), encoding="utf-8")
    (folder / "watchlist.yaml").write_text("watchlist:\n  tech:\n    - FPT\n", encoding="utf-8")
    monkeypatch.setattr(cli, "load_telegram_settings", lambda: pytest.fail("Unexpected secret access"))
    monkeypatch.setattr(telegram.TelegramClient, "_request", lambda *_: pytest.fail("Unexpected HTTP"))
    before = set(folder.iterdir())
    assert cli.main([kind, "--preview", "--test-layout", "--config", str(config_path), *extra]) == 0
    assert set(folder.iterdir()) == before
    assert "TEST — Bản xem thử giao diện" in capsys.readouterr().out


def test_test_layout_uses_separate_durable_dedup_key(folder, monkeypatch):
    from dataclasses import replace

    db = folder / "notify.sqlite3"
    sent = []

    def request(self, method, payload):
        sent.append(payload)
        return 200, response(ok=True, result={"message_id": 7})

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    monkeypatch.setattr(service, "MIN_INTERVAL", 0)
    monkeypatch.setattr("vietnam_stock_bot.notifications.history.MIN_INTERVAL", 0)
    assert service.send_notice(SETTINGS, db, TEST) == "sent"
    sample = replace(TEST, layout_test=True)
    assert service.send_notice(SETTINGS, db, sample, event_key="layout-test-v1:2026-11-27") == "sent"
    assert service.send_notice(SETTINGS, db, sample, event_key="layout-test-v1:2026-11-27") == "duplicate"
    assert service.send_notice(SETTINGS, db, TEST) == "duplicate"
    assert len(sent) == 2 and all(item["parse_mode"] == "HTML" for item in sent)
    assert "Bản xem thử giao diện" in sent[-1]["text"]
    assert history_summary(db) == {"sent": 2}
