"""Test Dashboard adapters using isolated SQLite and the shared offline pipeline."""

from dataclasses import replace
from argparse import Namespace
from datetime import datetime
from http.client import HTTPConnection
from threading import Thread
from uuid import uuid4

import pytest

from vietnam_stock_bot.chart_cli import build, stock_report
from vietnam_stock_bot.market.mock_quotes import mock_overview
from vietnam_stock_bot.providers.dnse_data import load_sessions
from vietnam_stock_bot.dashboard import make_server
from vietnam_stock_bot.dashboard_data import Dashboard, mock_report
from vietnam_stock_bot.settings import PROJECT_ROOT, load_settings
from vietnam_stock_bot.storage.watchlist import list_watchlist, sync_watchlist

AS_OF = datetime.fromisoformat("2026-11-27T13:00:00+07:00")


@pytest.fixture
def dashboard():
    folder = PROJECT_ROOT / "tests" / f"dashboard-test-{uuid4().hex}"
    folder.mkdir()
    try:
        settings = replace(load_settings(), database=folder / "local.sqlite3")
        sync_watchlist(settings)
        yield Dashboard(settings, sessions=PROJECT_ROOT / "config/hose-sessions.csv",
                        contract=PROJECT_ROOT / "config/dnse-contract.toml", clock=lambda: AS_OF)
    finally:
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()


def test_overview_and_panels_use_same_closed_candles(dashboard):
    _, _, _, latest, rows, signals, source, contract = dashboard.overview({"days": "14"})
    assert source == "sqlite" and contract == "CONTRACT_BLOCKED"
    assert latest.isoformat() == "2026-11-26"
    assert len(rows) == len([entry for entry in dashboard.watchlist()["entries"] if entry["enabled"]])
    row = next(row for row in rows if row["symbol"] == "FPT")
    stock = dashboard.stock({"symbol": "FPT", "days": "14"})
    expected = stock_report(dashboard.settings, dashboard.sessions, AS_OF, 14, {"symbol": "FPT", "exchange": "HOSE"})
    assert stock == expected
    assert row["latest_price_vnd"] == stock["latest"]["bar"]["close_vnd"]
    assert any(item["available_at"] == stock["latest_signal"]["available_at"] for item in signals if item["symbol"] == "FPT")
    replay = dashboard.backtest({"symbol": "FPT", "days": 14}, run=True)
    point = replay["chart_points"][-1]
    assert point["bar"]["close_vnd"] == row["latest_price_vnd"]
    assert point["ema20"] == stock["latest"]["ema20"] and point["ema50"] == stock["latest"]["ema50"]
    assert replay["signal_events"][-1]["kind"] == stock["latest_signal"]["kind"]
    assert dashboard.backtest({}) is None and dashboard.paper("practice")["status"] == "NO_DATA"


@pytest.mark.parametrize("symbol", ["VEA", "ACV"])
def test_unverified_venue_does_not_get_a_chart(dashboard, symbol):
    report = dashboard.stock({"symbol": symbol})
    assert (report["status"], report["reason"]) == ("NO_DATA", "VENUE_CALENDAR_NOT_VERIFIED")
    with pytest.raises(ValueError, match="VENUE_CALENDAR_NOT_VERIFIED"):
        dashboard.png({"symbol": symbol})


def test_watchlist_confirmation_and_telegram_preview(dashboard):
    payload = {"symbol": "ZZZ", "exchange": "HOSE", "action": "add", "group": "other"}
    dashboard.edit(payload)
    with pytest.raises(ValueError, match="xác nhận"):
        dashboard.edit(payload | {"action": "remove", "confirmed": False})
    assert any(row["symbol"] == "ZZZ" for row in dashboard.watchlist()["entries"])
    dashboard.edit(payload | {"action": "remove", "confirmed": True})
    assert not any(row["symbol"] == "ZZZ" for row in dashboard.watchlist()["entries"])
    preview = dashboard.previews({})
    assert "BOT_TREND" in preview["watchlist"] and "MOCK" in preview["market"]
    assert preview["history"] == {} and not dashboard.settings.database.with_suffix(".telegram.sqlite3").exists()
    with pytest.raises(ValueError, match="CONTRACT_BLOCKED"):
        mock_report({"source": "DNSE"})


def test_symbol_identity_survives_window_changes_png_and_caption(dashboard):
    reports = {ticker: dashboard.stock({"symbol": ticker, "days": 7}) for ticker in ("FPT", "HPG")}
    fpt, hpg = reports.values()
    assert fpt["latest"]["bar"]["close_vnd"] != hpg["latest"]["bar"]["close_vnd"]
    assert fpt["latest"]["bar"]["volume_shares"] != hpg["latest"]["bar"]["volume_shares"]
    assert fpt["latest"]["ema20"] != hpg["latest"]["ema20"]
    assert fpt["dataset_id"] != hpg["dataset_id"]
    hpg_wide = dashboard.stock({"symbol": "HPG", "days": 90})
    assert hpg_wide["dataset_id"] == hpg["dataset_id"] and hpg_wide["latest"] == hpg["latest"]
    assert len(hpg_wide["points"]) > len(hpg["points"])
    assert all(row["bar"]["closed_at"] <= AS_OF for row in hpg_wide["points"])
    with pytest.raises(ValueError, match="TIMEFRAME_NOT_SUPPORTED"):
        dashboard.stock({"symbol": "HPG", "timeframe": "H1"})
    _, entries = list_watchlist(dashboard.settings)
    quotes = {row["symbol"]: row for row in mock_overview(entries, AS_OF, load_sessions(dashboard.sessions))}
    keys = set()
    for symbol, report in reports.items():
        candle = report["latest"]["bar"]
        args = Namespace(as_of=AS_OF, symbol=symbol, kind="stock", days=7, sessions=dashboard.sessions)
        rendered, figure, caption, key = build(args, dashboard.settings)
        assert rendered == report and rendered["dataset_id"] == quotes[symbol]["dataset_id"]
        assert quotes[symbol]["latest_price_vnd"] == candle["close_vnd"]
        assert figure.axes[1].patches[-1].get_height() == candle["volume_shares"]
        assert f'{candle["close_vnd"]:,}'.replace(",", ".") in caption
        keys.add(key)
    assert len(keys) == 2
    with pytest.raises(ValueError, match="tương lai"):
        dashboard.stock({"symbol": "HPG", "as_of": "2026-11-27T13:01:00+07:00"})


def test_enabled_hose_datasets_have_distinct_series(dashboard):
    entries = dashboard.watchlist()["entries"]
    hose = [entry["symbol"] for entry in entries if entry["enabled"] and entry["exchange"] == "HOSE"]
    reports = [dashboard.stock({"symbol": symbol, "days": 90}) for symbol in hose]
    assert len(hose) == len({report["dataset_id"] for report in reports}) == 15
    windows = {
        tuple((point["bar"]["close_vnd"], point["bar"]["volume_shares"]) for point in report["points"])
        for report in reports
    }
    assert len(windows) == 15


def test_server_rejects_foreign_host_and_origin(dashboard):
    with make_server(0, dashboard) as server:
        assert server.server_address[0] == "127.0.0.1"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            conn = HTTPConnection(*server.server_address, timeout=3)
            conn.request("GET", "/api/watchlist", headers={"Host": "example.invalid"})
            response = conn.getresponse()
            assert response.status == 403
            response.read()
            conn.request("POST", "/api/watchlist", "{}",
                         {"Origin": "https://example.invalid", "Content-Type": "application/json"})
            response = conn.getresponse()
            assert response.status == 403
            response.read()
            conn.close()
        finally:
            server.shutdown()
            worker.join()
