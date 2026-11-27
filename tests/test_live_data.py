"""Isolation and freshness on the guarded DNSE SQLite analysis path."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from vietnam_stock_bot import live_data
from vietnam_stock_bot.providers import dnse_data
from vietnam_stock_bot.providers.dnse_client import DnseError
from vietnam_stock_bot.settings import PROJECT_ROOT


NOW = datetime.fromisoformat("2026-11-27T16:00:00+07:00")
SETTINGS = SimpleNamespace(database=PROJECT_ROOT / "config/dnse-contract.toml", history_lookback_sessions=200)
PATH = PROJECT_ROOT / "config/dnse-contract.toml"


def test_production_guard_stops_before_sqlite(monkeypatch):
    def forbidden(*args):
        raise AssertionError("SQLite touched behind guard")

    monkeypatch.setattr(live_data, "read_dnse_daily", forbidden)
    fpt = live_data.live_stock(SETTINGS, PATH, "FPT", "HOSE", NOW, 7, dashboard=True)
    hpg = live_data.live_stock(SETTINGS, PATH, "HPG", "HOSE", NOW, 7, dashboard=True)
    assert fpt["source"] == hpg["source"] == "DNSE"
    assert fpt["status"] == hpg["status"] == "CONTRACT_BLOCKED"
    assert fpt["points"] == hpg["points"] == []


def test_separate_dashboard_permission(monkeypatch):
    monkeypatch.setattr(live_data, "load_contract", lambda *a, **kw: {
        "price_basis": "unadjusted", "buffered_window": {"in_memory_analysis_provider_reference": "fixture"},
    })
    report = live_data.live_stock(SETTINGS, PATH, "FPT", "HOSE", NOW, 7, dashboard=True)
    assert report["reason"] == "FUNCTION_PERMISSION_UNCONFIRMED"


def test_strict_storage_approval_cannot_be_reused_across_symbols(monkeypatch):
    monkeypatch.setattr(dnse_data, "load_contract", lambda *a, **kw: {
        "price_basis_provider_reference": "fixture", "storage_provider_reference": "fixture",
        "confirmation_scope": "FPT/HOSE/D1",
    })
    with pytest.raises(DnseError, match="exact confirmed"):
        dnse_data.storage_contract(PATH, "strict", scope="HPG/HOSE/D1")


def test_dashboard_live_metadata_does_not_build_mock(monkeypatch):
    from vietnam_stock_bot import dashboard_data
    from vietnam_stock_bot.settings import load_settings

    def unexpected(*args):
        raise AssertionError("MOCK loaded in the LIVE metadata request")

    monkeypatch.setattr(dashboard_data, "make_series", unexpected)
    dashboard = dashboard_data.Dashboard(load_settings(), sessions=PATH.parent / "hose-sessions.csv",
                                         contract=PATH, clock=lambda: NOW)
    assert dashboard.overview({"metadata_only": "1"})[4:6] == ([], [])


def test_dnse_analysis_source_and_stale_signal_suppression(monkeypatch):
    sessions = live_data.venue_sessions(PATH.parent, "HOSE")
    dates = [day for day, (_, close) in sessions.items() if close <= NOW][-200:]
    rows = [
        dict(opened_at_utc=int(sessions[day][0].timestamp()), closed_at_utc=int(sessions[day][1].timestamp()),
             received_at_utc=int((sessions[day][1] + timedelta(minutes=1)).timestamp()),
             open_vnd=10_000+i*10, close_vnd=10_000+i*10, high_vnd=10_010+i*10,
             low_vnd=9_990+i*10, volume_shares=1000, price_basis="unadjusted")
        for i, day in enumerate(dates)
    ]
    monkeypatch.setattr(live_data, "load_contract", lambda *a, **kw: {
        "price_basis": "unadjusted", "buffered_window": {
            "in_memory_analysis_provider_reference": "fixture", "local_dashboard_provider_reference": "fixture",
        },
        "in_memory_analysis_provider_reference": "fixture",
        "local_dashboard_provider_reference": "fixture",
    })

    def fetch(database, symbol, exchange):
        assert exchange == "HOSE"
        if symbol == "FPT":
            return rows
        assert symbol == "HPG"
        prices = ("open_vnd", "high_vnd", "low_vnd", "close_vnd")
        return [row | {key: row[key] + 5000 for key in prices} for row in rows]

    monkeypatch.setattr(live_data, "read_dnse_daily", fetch)
    valid = live_data.live_stock(SETTINGS, PATH, "FPT", "HOSE", NOW, 7, dashboard=True)
    assert valid["status"] == "VALID" and valid["history_sessions_used"] == 200
    assert valid["latest_signal"]["mode"] == "LIVE" and valid["dataset_id"].startswith("DNSE:HOSE:FPT:")
    hpg = live_data.live_stock(SETTINGS, PATH, "HPG", "HOSE", NOW, 7, dashboard=True)
    assert hpg["status"] == "VALID" and hpg["dataset_id"] != valid["dataset_id"]
    assert hpg["latest"]["bar"]["close_vnd"] == valid["latest"]["bar"]["close_vnd"] + 5000
    rows[-1]["received_at_utc"] = int((NOW + timedelta(days=1)).timestamp())
    stale = live_data.live_stock(SETTINGS, PATH, "FPT", "HOSE", NOW, 7, dashboard=True)
    assert stale["status"] == "STALE" and stale["latest"] is not None
    assert stale["latest_available_session"] == dates[-2].isoformat()
    assert stale["latest_signal"] is None and all(point["signal"] is None for point in stale["points"])
    assert stale["dataset_id"] != valid["dataset_id"]
