"""Offline and mocked-delivery tests for the market monitoring workflow."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from vietnam_stock_bot import monitor_cli
from vietnam_stock_bot.market import workflow
from vietnam_stock_bot.market.report import build_snapshot
from vietnam_stock_bot.market.state import CycleBusy, cycle_lock
from vietnam_stock_bot.notifications.config import TelegramSettings
from vietnam_stock_bot.notifications.formatter import Notice
from vietnam_stock_bot.notifications.history import finish, reserve
from vietnam_stock_bot.notifications.service import recipient_key, send_notice
from vietnam_stock_bot.notifications.telegram import TelegramClient
from vietnam_stock_bot.settings import PROJECT_ROOT, load_settings
from vietnam_stock_bot.storage.database import initialize
from vietnam_stock_bot.storage.watchlist import WatchEntry

CONTRACT = PROJECT_ROOT / "config/dnse-contract.toml"
SESSIONS = PROJECT_ROOT / "config/hose-sessions.csv"
NOW = datetime(2026, 11, 25, 8, 30, tzinfo=timezone.utc)
TELEGRAM = TelegramSettings(True, "123:fixture_only_token", 12345, None)


@pytest.fixture
def local():
    # The workspace path also works under the Windows sandbox.
    root = PROJECT_ROOT / "tests" / f"monitor-cycle-{uuid4().hex}"
    root.mkdir()
    config = root / "application.toml"
    original = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    config.write_text(original.replace("../data/vietnam_stock.sqlite3", "practice.sqlite3"), encoding="utf-8")
    (root / "watchlist.yaml").write_text(
        "watchlist:\n  practice:\n    - FPT\n    - HPG\n    - MBB\n    - VCB\n",
        encoding="utf-8",
    )
    try:
        yield config, load_settings(config)
    finally:
        for child in root.iterdir():
            child.unlink()
        root.rmdir()


def cycle(settings, **kwargs):
    return workflow.run_cycle(
        settings, CONTRACT, SESSIONS, **({"action": "cycle", "mock": True, "now": NOW} | kwargs),
    )


def test_preview_is_read_only_and_contains_vietnamese_daily_report(local, monkeypatch):
    config, settings = local
    before = set(config.parent.iterdir())
    monkeypatch.setattr(workflow, "load_telegram_settings", lambda: pytest.fail("Read secrets"))
    result = cycle(settings, dry_run=True)
    assert set(config.parent.iterdir()) == before
    assert "Báo cáo cuối phiên" in result["report"] and "MOCK" in result["report"]
    assert "Watchlist" in result["report"] and "VN-Index" not in result["report"]
    snap = result["snapshot"]
    assert (snap["up"], snap["down"], snap["flat"]) == (2, 1, 1)
    assert snap["volume_shares"] == 58000
    assert snap["traded_value_vnd"] is None


def test_mock_update_report_and_repeat_do_not_write_market_candles(local):
    _, settings = local
    initialize(settings)
    before = settings.database.read_bytes()
    assert cycle(settings, action="update", scheduled=True)["status"] == "ok"
    for _ in range(2):
        result = cycle(settings, action="report", scheduled=True)
        assert result["snapshot"]["session"] == "2026-11-25"
    assert settings.database.read_bytes() == before
    with closing(sqlite3.connect(settings.database)) as connection:
        assert connection.execute("SELECT count(*) FROM market_candles").fetchone()[0] == 0
    with closing(sqlite3.connect(settings.database.with_suffix(".monitor.sqlite3"))) as connection:
        assert connection.execute(
            "SELECT count(*) FROM monitor_outbox WHERE kind='daily_summary'"
        ).fetchone()[0] == 1


@pytest.mark.parametrize(("stamp", "reason"), [
    (datetime(2026, 11, 24, 8, 30, tzinfo=timezone.utc), "NON_TRADING_DAY"),
    (datetime(2026, 11, 25, 7, 59, tzinfo=timezone.utc), "SESSION_NOT_CLOSED"),
])
def test_scheduled_market_runs_respect_hose_calendar(local, monkeypatch, stamp, reason):
    _, settings = local
    monkeypatch.setattr(workflow, "mock_quote", lambda *_: pytest.fail("Read quote"))
    result = cycle(settings, now=stamp, scheduled=True, action="update")
    assert (result["status"], result["detail"]) == ("skipped", reason)


def test_report_requires_a_current_snapshot_and_error_is_journaled(local):
    _, settings = local
    assert cycle(settings, action="report")["detail"] == "SNAPSHOT_MISSING"
    history = workflow.monitoring_status(settings)
    assert history["errors"][0]["detail"] == "SNAPSHOT_MISSING"
    assert history["telegram_test_api_accepted"] is False


def test_per_symbol_failure_stale_missing_and_invalid_are_isolated():
    entries = [WatchEntry(symbol, "HOSE", "practice", True) for symbol in ("FPT", "HPG", "MBB", "SSI", "VCB")]
    close = NOW - timedelta(minutes=30)

    def provider(symbol, exchange, stamp):
        if symbol == "HPG":
            raise TimeoutError("fixture-only failure")
        if symbol == "MBB":
            return None
        return {"price": 100, "previous_close": 0 if symbol == "VCB" else 90, "volume": 50,
                "timestamp": stamp - timedelta(days=1) if symbol == "SSI" else stamp}

    result = build_snapshot(
        entries, provider=provider, mock=True, session_close=close, now=NOW, system_status="CONTRACT_BLOCKED",
    )
    assert [row["data_status"] for row in result["rows"]] == [
        "MOCK", "PROVIDER_UNAVAILABLE", "NO_DATA", "STALE", "INVALID",
    ]
    assert result["up"] == 1 and len(result["issues"]) == 4
    assert result["volume_shares"] is None
    assert result["rows"][3]["latest_price_vnd"] is None


def test_cycle_lock_rejects_overlap(local):
    _, settings = local
    with cycle_lock(settings.database.with_suffix(".monitor-lock.sqlite3")):
        with pytest.raises(CycleBusy, match="CYCLE_BUSY"):
            cycle(settings)
    assert cycle(settings)["status"] == "ok"


def test_monitoring_never_reads_blocked_dnse_prices(local, monkeypatch):
    _, settings = local
    monkeypatch.setattr(workflow, "mock_quote", lambda *_: pytest.fail("Unexpected mock fallback"))
    result = cycle(settings, mock=False)
    assert result["system_status"] == "CONTRACT_BLOCKED"
    assert all(row["data_status"] == "CONTRACT_BLOCKED" and row["latest_price_vnd"] is None
               for row in result["snapshot"]["rows"])
    assert not settings.database.exists()


def test_health_transitions_detect_recurring_failures_same_day(local, monkeypatch):
    _, settings = local
    original = workflow.mock_quote

    def broken(symbol, exchange, stamp):
        if symbol == "FPT":
            raise TimeoutError
        return original(symbol, exchange, stamp)

    for provider, expected in (
        (broken, "new_error"), (broken, "ongoing"), (original, "recovered"), (broken, "new_error"),
    ):
        monkeypatch.setattr(workflow, "mock_quote", provider)
        result = cycle(settings, action="update")
        assert result["quality_transition"] == expected
        assert result["mock_provider_transition"] == expected
    with closing(sqlite3.connect(settings.database.with_suffix(".monitor.sqlite3"))) as connection:
        rows = connection.execute(
            "SELECT event_key,data_status FROM monitor_outbox WHERE kind='data_quality' ORDER BY rowid"
        ).fetchall()
        assert [row[1] for row in rows] == ["NEW_ERROR", "RECOVERED", "NEW_ERROR"]
        assert len(set(row[0] for row in rows)) == 3


def test_send_requires_telegram_test_for_configured_recipient(local, monkeypatch):
    _, settings = local
    monkeypatch.setattr(workflow, "load_telegram_settings", lambda: TELEGRAM)
    monkeypatch.setattr(TelegramClient, "_request", lambda *_: pytest.fail("Unexpected Telegram HTTP"))
    path = settings.database.with_suffix(".telegram.sqlite3")
    reserve(path, recipient_key(999), "test:other", "test", NOW.timestamp())
    finish(path, recipient_key(999), "test:other", "sent", None, 0)
    result = cycle(settings, send_live=True)
    assert result["delivery_error"] == "TELEGRAM_TEST_NOT_ACCEPTED"


def test_approved_daily_report_uses_notification_service_and_is_deduplicated(local, monkeypatch):
    _, settings = local
    monkeypatch.setattr(workflow, "load_telegram_settings", lambda: TELEGRAM)
    path = settings.database.with_suffix(".telegram.sqlite3")
    recipient = recipient_key(TELEGRAM.chat_id)
    reserve(path, recipient, "test:accepted", "test", NOW.timestamp())
    finish(path, recipient, "test:accepted", "sent", None, 0)
    requests = []

    def request(self, method, payload):
        assert method == "sendMessage" and payload["chat_id"] == TELEGRAM.chat_id
        assert "fixture_only_token" not in payload["text"]
        requests.append(payload["text"])
        return 200, b'{"ok":true,"result":{"message_id":1}}'

    monkeypatch.setattr(TelegramClient, "_request", request)
    monkeypatch.setattr(workflow.time, "sleep", lambda _: None)
    cycle(settings, send_live=True)
    cycle(settings, send_live=True)
    assert len([text for text in requests if "Báo cáo cuối phiên" in text and "MOCK" in text]) == 1


def test_non_mock_daily_notice_cannot_be_sent(local, monkeypatch):
    _, settings = local
    monkeypatch.setattr(TelegramClient, "_request", lambda *_: pytest.fail("Unexpected Telegram HTTP"))
    with pytest.raises(ValueError, match="Only MOCK"):
        send_notice(TELEGRAM, settings.database, Notice("daily_summary", "DNSE", NOW, "VALID", "fixture"))


@pytest.mark.parametrize(("stamp", "day", "first", "last_closed"), [
    (datetime(2026, 11, 23, 19, tzinfo=timezone.utc), "2026-11-24", "2026-11-18", "2026-11-23"),
    (datetime(2026, 11, 25, 7, 59, tzinfo=timezone.utc), "2026-11-25", "2026-11-19", "2026-11-23"),
    (datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc), "2026-11-25", "2026-11-19", "2026-11-25"),
    (datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc), "2026-11-28", "2026-11-22", "2026-11-27"),
])
def test_reporting_window_uses_vietnam_calendar_and_only_closed_sessions(local, stamp, day, first, last_closed):
    _, settings = local
    snapshot = cycle(settings, now=stamp, dry_run=True)["snapshot"]
    window = snapshot["time_window"]
    assert window["current_datetime"].startswith(day) and window["current_datetime"].endswith("+07:00")
    assert window["analysis_start_date"] == first and window["analysis_end_date"] == day
    assert window["latest_closed_session"] == snapshot["session"] == last_closed
    assert "2026-11-24" not in window["closed_sessions_in_window"]
    assert window["closed_sessions_in_window"][-1] == last_closed
    assert window["latest_available_provider_timestamp"] is None
    assert window["data_retrieval_timestamp"] is None
    assert window["history_status"] == "INSUFFICIENT_DATA"
    assert window["data_freshness"] == "MOCK"


@pytest.mark.parametrize(("days", "first"), [(14, "2026-11-12"), (30, "2026-10-27")])
def test_monitoring_toml_supports_configured_calendar_windows(local, days, first):
    config, _ = local
    text = config.read_text(encoding="utf-8-sig")
    config.write_text(text.replace("analysis_window_days = 7", f"analysis_window_days = {days}"), encoding="utf-8")
    window = cycle(load_settings(config), dry_run=True)["time_window"]
    assert window["analysis_start_date"] == first
    assert window["history_lookback_sessions"] == 200


def test_incomplete_watchlist_is_distinct_from_mock_origin(local, monkeypatch):
    _, settings = local
    original = workflow.mock_quote
    monkeypatch.setattr(workflow, "mock_quote", lambda ticker, *args: None if ticker == "FPT" else original(ticker, *args))
    result = cycle(settings, dry_run=True)
    assert result["mode"] == "MOCK"
    assert result["time_window"]["data_freshness"] == "INCOMPLETE"
    assert "Khoảng báo cáo (7 ngày lịch)" in result["report"]
    assert "FPT (NO_DATA)" in result["report"]


def test_dynamic_window_rejects_reference_calendar_that_ended(local):
    _, settings = local
    result = cycle(settings, now=datetime(2027, 1, 4, 10, tzinfo=timezone.utc), dry_run=True)
    assert result["status"] == "error" and result["detail"] == "CALENDAR_OUT_OF_RANGE"
    assert "snapshot" not in result


def test_auto_update_can_be_disabled_and_cannot_bypass_dnse_gate(local):
    from dataclasses import replace

    _, settings = local
    disabled = cycle(replace(settings, auto_update_enabled=False), action="update", scheduled=True, dry_run=True)
    assert disabled["detail"] == "AUTO_UPDATE_DISABLED"
    blocked = cycle(settings, mock=False, action="update", scheduled=True, dry_run=True)
    assert blocked["time_window"]["data_freshness"] == "CONTRACT_BLOCKED"
    assert blocked["time_window"]["data_retrieval_timestamp"] is None
