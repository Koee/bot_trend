"""Offline indicator, data-quality, and signal tests."""

import json
from dataclasses import replace
from datetime import datetime

import pytest

from vietnam_stock_bot.analysis.daily import analyze_mock_d1
from vietnam_stock_bot.analysis.indicators import ema, technical_points
from vietnam_stock_bot.analysis.mock_data import mock_bars
from vietnam_stock_bot import analysis_cli
from vietnam_stock_bot.providers.dnse_data import load_sessions
from vietnam_stock_bot.settings import PROJECT_ROOT

AS_OF = datetime.fromisoformat("2026-11-27T16:00:00+07:00")


@pytest.fixture(scope="module")
def sessions():
    return load_sessions(PROJECT_ROOT / "config/hose-sessions.csv")


@pytest.mark.parametrize("period", [20, 50])
def test_ema_matches_independent_constant_step_response(period):
    # After a seed of 100 followed by two closes at 151, the error decays
    # by ((period - 1) / (period + 1)) on each update.
    result = ema([100] * period + [151, 151], period)
    assert result[:period - 1] == [None] * (period - 1)
    assert result[period - 1] == 100
    assert result[-1] == pytest.approx(151 - 51 * ((period - 1) / (period + 1)) ** 2)
    assert ema([100] * (period - 1), period) == [None] * (period - 1)


@pytest.mark.parametrize(("scenario", "trend", "kind", "reason"), [
    ("up", "UP", "WATCH", "NO_CONFIRMED_SETUP"),
    ("down", "DOWN", "SELL_WARNING", "EMA_DOWN_TREND"),
    ("sideways", "SIDEWAYS", "WATCH", "NO_CONFIRMED_SETUP"),
    ("breakout", "UP", "BUY_SETUP", "VOLUME_CONFIRMED"),
    ("false-breakout", "SIDEWAYS", "WATCH", "INTRADAY_BREAKOUT_REJECTED"),
    ("volume-spike", "SIDEWAYS", "WATCH", "HIGH_VOLUME_WITHOUT_PRICE_CONFIRMATION"),
])
def test_offline_fixture_signal_scenarios(sessions, scenario, trend, kind, reason):
    bars = mock_bars(sessions, AS_OF, scenario)
    result = analyze_mock_d1(bars, sessions, symbol="FPT", as_of=AS_OF)
    assert result["status"] == result["source"] == "MOCK"
    assert result["history_sessions_used"] == 200
    assert result["latest"]["trend"] == trend
    signal = result["latest_signal"]
    assert signal["kind"] == kind and reason in signal["reasons"]
    assert signal["available_at"] == bars[-1].closed_at
    assert signal["mode"] == "MOCK" and signal["rule_version"] == result["rule_version"]


@pytest.mark.parametrize(("scenario", "status"), [
    ("missing", "INCOMPLETE"), ("stale", "STALE"), ("invalid", "INVALID"),
    ("short-history", "INSUFFICIENT_DATA"),
])
def test_data_health_blocks_latest_signal(sessions, scenario, status):
    result = analyze_mock_d1(mock_bars(sessions, AS_OF, scenario), sessions, symbol="FPT", as_of=AS_OF)
    assert result["status"] == status and result["latest_signal"] is None


def test_previous_twenty_sessions_exclude_current_bar(sessions):
    bars = mock_bars(sessions, AS_OF, "breakout")
    point = technical_points(bars)[-1]
    preceding = bars[-21:-1]
    assert point.resistance20_vnd == max(bar.high_vnd for bar in preceding) < bars[-1].high_vnd
    assert point.support20_vnd == min(bar.low_vnd for bar in preceding)
    assert point.volume_ma20_shares == 1000 and point.volume_ratio == 2
    assert technical_points(bars[:20])[-1].volume_ma20_shares is None


def test_low_volume_breakout_stays_watch(sessions):
    bars = mock_bars(sessions, AS_OF, "breakout")
    bars[-1] = replace(bars[-1], volume_shares=1499)
    signal = analyze_mock_d1(bars, sessions, symbol="FPT", as_of=AS_OF)["latest_signal"]
    assert signal["kind"] == "WATCH" and "VOLUME_NOT_CONFIRMED" in signal["reasons"]


def test_zero_average_volume_is_missing_ratio_not_zero(sessions):
    bars = mock_bars(sessions, AS_OF, "breakout")
    bars[-21:-1] = [replace(bar, volume_shares=0) for bar in bars[-21:-1]]
    result = analyze_mock_d1(bars, sessions, symbol="FPT", as_of=AS_OF)
    assert result["status"] == "INSUFFICIENT_DATA"
    assert result["latest"]["volume_ma20_shares"] == 0
    assert result["latest"]["volume_ratio"] is None and result["latest_signal"] is None


@pytest.mark.parametrize("days", [7, 14, 30])
def test_window_uses_previous_close_and_longer_ema_history(sessions, days):
    bars = mock_bars(sessions, AS_OF, "up")
    result = analyze_mock_d1(bars, sessions, symbol="FPT", as_of=AS_OF, window_days=days)
    start = datetime.fromisoformat(result["window_start"]).date()
    window = [bar for bar in bars if bar.session_date >= start]
    baseline = bars[-len(window)-1].close_vnd
    summary = result["window_summary"]
    assert summary["sessions"] == len(window) < 50
    assert summary["change_vnd"] == bars[-1].close_vnd - baseline
    assert summary["volume_shares"] == len(window) * 1000
    assert result["latest"]["ema50"] == technical_points(bars)[-1].ema50
    assert len(result["points"]) == len(window)


def test_as_of_does_not_look_at_open_or_future_bar(sessions):
    as_of = datetime.fromisoformat("2026-11-26T10:00:00+07:00")
    bars = mock_bars(sessions, as_of, "up")
    expected = analyze_mock_d1(bars, sessions, symbol="FPT", as_of=as_of)
    for iso_date in ("2026-11-26", "2026-11-27"):
        day = datetime.fromisoformat(iso_date).date()
        opening, closing = sessions[day]
        bars.append(replace(bars[-1], session_date=day, opened_at=opening, closed_at=closing, volume_shares=-5))
    assert analyze_mock_d1(bars, sessions, symbol="FPT", as_of=as_of) == expected
    assert expected["latest_closed_session"] == "2026-11-25"


def test_empty_and_duplicate_bars_are_classified(sessions):
    assert analyze_mock_d1([], sessions, symbol="FPT", as_of=AS_OF)["status"] == "NO_DATA"
    bars = mock_bars(sessions, AS_OF, "up")
    assert analyze_mock_d1(bars + bars[-1:], sessions, symbol="FPT", as_of=AS_OF)["status"] == "INVALID"


def test_cli_mock_json_is_repeatable_and_never_connects_to_sqlite(capsys, monkeypatch):
    import sqlite3

    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kwargs: pytest.fail("Unexpected database access"))
    args = ["--mock", "--scenario", "breakout", "--as-of", AS_OF.isoformat()]
    assert analysis_cli.main(args) == 0
    raw = capsys.readouterr().out
    assert analysis_cli.main(args) == 0
    assert raw == capsys.readouterr().out
    result = json.loads(raw)
    assert result["latest_signal"]["kind"] == "BUY_SETUP" and result["mode"] == "MOCK"


def test_cli_requires_mock(capsys):
    with pytest.raises(SystemExit, match="2"):
        analysis_cli.main([])
    assert "--mock" in capsys.readouterr().err
