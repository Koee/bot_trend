"""Coordinate a single session-aware monitoring cycle without calling DNSE."""

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

from ..history import MARKET_TZ
from ..notifications.config import load_telegram_settings
from ..notifications.formatter import Notice, format_notice
from ..notifications.history import MIN_INTERVAL, accepted_test, history_summary
from ..notifications.service import recipient_key, require_telegram, send_notice
from ..notifications.telegram import TelegramError
from ..providers.dnse_client import DnseError
from ..providers.dnse_data import load_contract, load_sessions
from ..storage.watchlist import list_watchlist
from .mock_quotes import d1_provider, mock_quote
from .report import build_snapshot, daily_notice, snapshot_freshness
from .state import (
    cycle_lock, open_state, queue, read_snapshot, read_state, status, store_snapshot, transition,
)
from .time_window import reporting_dates


def provider_status(contract):
    try:
        load_contract(contract, mode="buffered_window")
    except (OSError, ValueError, TypeError, AttributeError, DnseError):
        return "CONTRACT_BLOCKED"
    return "PROVIDER_UNAVAILABLE"


def monitoring_status(settings):
    telegram_history = settings.database.with_suffix(".telegram.sqlite3")
    return status(settings.database.with_suffix(".monitor.sqlite3")) | {
        "telegram_test_api_accepted": accepted_test(telegram_history),
        "telegram_history": history_summary(telegram_history),
    }


def _session(sessions, today, now, scheduled):
    if scheduled:
        if not min(sessions) <= today <= max(sessions):
            raise ValueError("CALENDAR_OUT_OF_RANGE")
        if today not in sessions:
            return None, "NON_TRADING_DAY"
        close = sessions[today][1]
        return (close, None) if close <= now else (None, "SESSION_NOT_CLOSED")
    closed = [closing for _, closing in sessions.values() if closing <= now]
    return (max(closed), None) if closed else (None, "NO_CLOSED_SESSION")


def _prepare(settings, contract, sessions, *, action, mock, scheduled, now, database):
    system = provider_status(contract)
    mode = "MOCK" if mock else "OFFLINE"
    sessions = load_sessions(sessions)
    local_now = now.astimezone(settings.timezone)
    first, today = reporting_dates(now, settings.analysis_window_days)
    closed = sorted(day for day, (_, close) in sessions.items() if close <= now)
    calendar_current = min(sessions) <= today <= max(sessions)
    window = {
        "current_datetime": local_now.isoformat(),
        "analysis_start_date": first.isoformat(),
        "analysis_end_date": today.isoformat(),
        "analysis_window_days": settings.analysis_window_days,
        "latest_closed_session": closed[-1].isoformat() if closed else None,
        "closed_sessions_in_window": [day.isoformat() for day in closed if first <= day <= today],
        "history_lookback_sessions": settings.history_lookback_sessions,
        "history_status": "CONTRACT_BLOCKED" if not mock and system == "CONTRACT_BLOCKED"
        else "INSUFFICIENT_DATA",
        "latest_available_provider_timestamp": None,
        "data_retrieval_timestamp": None,
        "data_freshness": "CONTRACT_BLOCKED" if not mock and system == "CONTRACT_BLOCKED" else "NO_DATA",
    }
    result = {
        "action": action, "mode": mode, "system_status": system, "trading_enabled": False,
        "time_window": window,
    }
    if not calendar_current:
        return result | {"status": "error", "detail": "CALENDAR_OUT_OF_RANGE"}
    if action == "health":
        return result | {"status": "ok"}
    if scheduled and action in {"cycle", "update"} and not settings.auto_update_enabled:
        return result | {"status": "skipped", "detail": "AUTO_UPDATE_DISABLED"}
    close, skipped = _session(sessions, today, now, scheduled)
    if skipped:
        return result | {"status": "skipped", "detail": skipped}
    day = close.astimezone(MARKET_TZ).date().isoformat()
    if action == "report":
        snapshot = read_snapshot(database, day, mode)
        if snapshot is None:
            return result | {"status": "error", "detail": "SNAPSHOT_MISSING"}
    else:
        _, entries = list_watchlist(settings)
        if mock:
            get_d1 = d1_provider(entries, sessions)

            def provider(symbol, exchange, stamp):
                if exchange is None:
                    return mock_quote(symbol, exchange, stamp)
                return get_d1(symbol, exchange, stamp)
        else:
            provider = None
        snapshot = build_snapshot(
            entries, provider=provider, mock=mock,
            session_close=close, now=now, system_status=system,
        )
    snapshot["system_status"] = system
    window.update(
        data_freshness=snapshot_freshness(snapshot),
        observation_timestamp=snapshot["observed_at"],
    )
    snapshot["time_window"] = window
    outcome = "degraded" if snapshot["issues"] or not mock else "ok"
    result.update(snapshot=snapshot, status=outcome)
    if action in {"cycle", "report"}:
        result["report"] = format_notice(daily_notice(snapshot))
    return result


def _record(database, result, now):
    action, mode = result["action"], result["mode"]
    snapshot = result.get("snapshot")
    with database:
        if result["status"] != "skipped":
            system = result["system_status"]
            result["provider_transition"] = transition(
                database, "dnse_provider", system, now, "LOCAL", system, "provider_connection",
            )
        if snapshot is not None:
            if action in {"cycle", "update"}:
                store_snapshot(database, snapshot)
                if mode == "MOCK":
                    failed = sorted({
                        row["symbol"] for row in snapshot["rows"]
                        if row["data_status"] == "PROVIDER_UNAVAILABLE"
                    })
                    result["mock_provider_transition"] = transition(
                        database, "mock_provider", ",".join(failed), now, "MOCK",
                        ", ".join(failed) or "Nguồn mô phỏng đã phản hồi.",
                        "provider_connection",
                    )
                issues = snapshot["issues"]
                fingerprint = json.dumps(sorted({
                    (item["symbol"], item["exchange"] or "", str(item["status"])) for item in issues
                }))
                detail = f"{len(issues)} mã lỗi hoặc thiếu trên {snapshot['tracked']} mã theo dõi."
                result["quality_transition"] = transition(
                    database, f"quality:{mode}", fingerprint if issues else "", now,
                    "MOCK" if mode == "MOCK" else "LOCAL", detail, "data_quality",
                )
            if mode == "MOCK" and action in {"cycle", "report"}:
                queue(database, f"monitor:{mode}:{snapshot['session']}", daily_notice(snapshot))
        _journal(database, result, now)


def _journal(database, result, now):
    detail = result.get("detail")
    if result["status"] == "degraded" and result.get("snapshot"):
        detail = json.dumps(result["snapshot"]["issues"], ensure_ascii=True)
    database.execute(
        "INSERT INTO monitor_runs(started_at,action,mode,status,detail) VALUES (?,?,?,?,?)",
        (now.isoformat(), result["action"], result["mode"], result["status"], detail),
    )


def _deliver(settings, database, telegram, result):
    path = settings.database.with_suffix(".telegram.sqlite3")
    deliveries = []
    pending = database.execute(
        """
        SELECT event_key, kind, source, observed_at, data_status, content
        FROM monitor_outbox WHERE delivery='pending' AND (
            (kind='daily_summary' AND event_key=?)
            OR (kind='data_quality' AND source=? AND ?)
            OR (kind='provider_connection' AND (source='LOCAL' OR source=? AND ?))
        )
        ORDER BY (kind='daily_summary') DESC, rowid LIMIT 3
        """, (
            f"monitor:MOCK:{result['snapshot']['session']}"
            if result["mode"] == "MOCK" and "report" in result else "",
            "MOCK" if result["mode"] == "MOCK" else "LOCAL",
            result["action"] != "health",
            "MOCK" if result["mode"] == "MOCK" else "LOCAL",
            result["action"] != "health",
        ),
    ).fetchall()
    for index, (key, kind, source, stamp, state, content) in enumerate(pending):
        if index and deliveries[-1]["status"] == "sent":
            time.sleep(MIN_INTERVAL)
        notice = Notice(kind, source, datetime.fromisoformat(stamp), state, content)
        try:
            outcome = send_notice(telegram, path, notice, event_key=key)
        except TelegramError as error:
            outcome = "unknown" if error.uncertain else "rejected"
            deliveries.append({"kind": kind, "status": outcome, "error": error.code})
            if error.code != "RATE_LIMITED":
                _finish_delivery(database, key, outcome)
            break
        deliveries.append({"kind": kind, "status": outcome})
        if outcome == "rate_limited":
            break
        _finish_delivery(database, key, outcome)
    return deliveries


def _finish_delivery(database, key, outcome):
    with database:
        database.execute("UPDATE monitor_outbox SET delivery=? WHERE event_key=?", (outcome, key))


def run_cycle(settings, contract, sessions, *, action, mock=False, scheduled=False,
              dry_run=False, send_live=False, now=None):
    if dry_run and send_live:
        raise ValueError("DRY_RUN_CANNOT_SEND")
    now = now or datetime.now(timezone.utc)
    state_path = settings.database.with_suffix(".monitor.sqlite3")
    if dry_run:
        with read_state(state_path) as database:
            return _prepare(
                settings, contract, sessions, action=action, mock=mock,
                scheduled=scheduled, now=now, database=database,
            ) | {"dry_run": True}

    with cycle_lock(settings.database.with_suffix(".monitor-lock.sqlite3")):
        with closing(open_state(state_path)) as database:
            try:
                result = _prepare(
                    settings, contract, sessions, action=action, mock=mock,
                    scheduled=scheduled, now=now, database=database,
                )
            except (OSError, ValueError, TypeError, KeyError, DnseError, sqlite3.Error) as error:
                code = "CALENDAR_OUT_OF_RANGE" if str(error) == "CALENDAR_OUT_OF_RANGE" else "CYCLE_INPUT_ERROR"
                result = {"action": action, "mode": "MOCK" if mock else "OFFLINE",
                          "status": "error", "detail": code}
                with database:
                    _journal(database, result, now)
                return result
            _record(database, result, now)
            if send_live and result["status"] not in {"skipped", "error"}:
                _send_if_accepted(settings, database, result, now)
            return result


def _send_if_accepted(settings, database, result, now):
    path = settings.database.with_suffix(".telegram.sqlite3")
    try:
        telegram = load_telegram_settings()
        require_telegram(telegram, recipient=True)
        if not accepted_test(path, recipient_key(telegram.chat_id)):
            raise ValueError("TELEGRAM_TEST_NOT_ACCEPTED")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        detail = ("TELEGRAM_TEST_NOT_ACCEPTED" if str(error) == "TELEGRAM_TEST_NOT_ACCEPTED"
                  else "TELEGRAM_NOT_CONFIGURED")
        result["delivery_error"] = detail
    else:
        result["deliveries"] = _deliver(settings, database, telegram, result)
        if any("error" in delivery for delivery in result["deliveries"]):
            result["delivery_error"] = "TELEGRAM_DELIVERY_FAILED"
    if "delivery_error" in result:
        with database:
            _journal(database, result | {"status": "error", "detail": result["delivery_error"]}, now)
