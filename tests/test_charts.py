"""Offline contract tests for chart values and Telegram photo delivery."""

from datetime import datetime, timedelta
import json
from uuid import uuid4

import pytest

from vietnam_stock_bot import chart_cli, charts
from vietnam_stock_bot.notifications import service, telegram
from vietnam_stock_bot.notifications.config import TelegramSettings
from vietnam_stock_bot.notifications.history import history_summary

NOW = datetime.fromisoformat("2026-11-27T16:00:00+07:00")
TOKEN = "123456789:fixture_private_token"


@pytest.fixture
def tmp_path():
    folder = chart_cli.PROJECT_ROOT / "tests" / f"chart-test-{uuid4().hex}"
    folder.mkdir()
    try:
        yield folder
    finally:
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()


def bar(stamp):
    return {"session_date": stamp.date(), "opened_at": stamp.replace(hour=9), "closed_at": stamp,
            "open_vnd": 100, "close_vnd": 110, "low_vnd": 95, "high_vnd": 112,
            "volume_shares": 713}


def test_price_figure_uses_report_values_and_event_times():
    visible = NOW - timedelta(days=1)
    point = {"bar": bar(visible), "ema20": 103.25, "ema50": 97.75, "volume_ma20_shares": 713.5}
    future = {"bar": bar(NOW + timedelta(days=1))}
    signals = [{"kind": "BUY_SETUP", "available_at": visible},
               {"kind": "SELL_WARNING", "available_at": visible.replace(hour=9)}]
    fills = [{"side": "BUY", "executed_at": visible.replace(hour=9), "fill_vnd": 102}]
    figure = charts.price_figure({"source": "MOCK", "status": "MOCK"}, [point, future],
                                 signals, fills, "FPT · HOSE", visible.date(), NOW)
    price, volume = figure.axes
    assert [list(line.get_ydata()) for line in price.lines] == [[103.25], [97.75]]
    assert volume.patches[0].get_height() == 713
    assert list(volume.lines[0].get_ydata()) == [713.5]
    assert len(price.patches) == 1 and price.patches[0].get_height() == 10
    markers = {item.get_label(): item.get_offsets().tolist() for item in price.collections}
    assert markers["BUY_SETUP"] == [[0.0, 110.0]]
    assert markers["Vào mô phỏng"] == [[-.25, 102.0]]
    assert "SELL_WARNING" not in markers
    assert any(text.get_text() == "MOCK" for text in price.texts)
    assert charts.png_bytes(figure).startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("days", [7, 14, 30, 90])
def test_window_reuses_analysis_and_caption(days, monkeypatch):
    args = chart_cli.argparse.Namespace(kind="stock", symbol="FPT", days=days, as_of=NOW,
                                       sessions=chart_cli.PROJECT_ROOT / "config/hose-sessions.csv")
    monkeypatch.setattr(chart_cli, "universe", lambda *_: ("SQLITE", [{"symbol": "FPT", "exchange": "HOSE"}]))
    report, figure, caption, key = chart_cli.build(args, type("Settings", (), {"history_lookback_sessions": 200})())
    assert (NOW.date() - datetime.fromisoformat(report["window_start"]).date()).days == days - 1
    assert figure.axes[0].lines[0].get_ydata().tolist() == [point["ema20"] for point in report["points"]]
    assert "<b>BOT_TREND" in caption and "MOCK" in caption and len(key) == 64


@pytest.mark.parametrize("symbol", ["VEA", "ACV"])
def test_unverified_venue_has_no_chart(symbol, monkeypatch):
    args = chart_cli.argparse.Namespace(kind="stock", symbol=symbol, days=7, as_of=NOW)
    monkeypatch.setattr(chart_cli, "universe", lambda *_: ("SQLITE", [{"symbol": symbol, "exchange": "UPCOM"}]))
    with pytest.raises(ValueError, match="NO_DATA / VENUE_CALENDAR_NOT_VERIFIED"):
        chart_cli.build(args, None)


def test_missing_or_unclosed_data_rejected():
    with pytest.raises(ValueError, match="NO_DATA"):
        charts.price_figure({"source": "MOCK"}, [{"bar": bar(NOW + timedelta(hours=1))}],
                            [], [], "FPT", NOW.date(), NOW)


def test_backtest_plots_provided_curves_only():
    equity = [{"at": NOW.isoformat(), "equity_vnd": 900}]
    curve = [{"at": NOW.isoformat(), "drawdown_pct": 0.123}]
    report = {"source": "MOCK", "data_status": "MOCK", "instruments": ["FPT:HOSE"],
              "analysis_window": {"start": str(NOW.date()), "as_of": NOW.isoformat()},
              "equity_curve": equity, "metrics": {"drawdown_curve": curve, "buy_and_hold_return_pct": 40}}
    upper, lower = charts.backtest_figure(report).axes
    assert [list(line.get_ydata()) for line in upper.lines] == [[900]]
    assert list(lower.lines[0].get_ydata()) == [0.123]
    report["benchmark_curve"] = equity
    assert len(charts.backtest_figure(report).axes[0].lines) == 2


@pytest.fixture
def photo():
    import struct

    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", 1280, 1120)


def test_photo_http_multipart_reuses_history(photo, monkeypatch, tmp_path):
    calls = []

    class Connection:
        def __init__(self, host, **options):
            assert host == "api.telegram.org"

        def request(self, verb, path, **options):
            calls.append(options)
            assert verb == "POST" and path.endswith("/sendPhoto")

        def getresponse(self):
            return type("Response", (), {"status": 200, "read": lambda *_: b'{"ok":true,"result":{"message_id":7}}'})()

        def close(self):
            pass

    monkeypatch.setattr(telegram.http.client, "HTTPSConnection", Connection)
    settings = TelegramSettings(True, TOKEN, 123, None)
    db = tmp_path / "history.sqlite3"
    options = {"kind": "stock_chart", "event_key": "fixture"}
    report = {"source": "MOCK", "status": "MOCK"}
    assert service.send_chart(settings, db, report, photo, "<b>MOCK</b>", **options) == "sent"
    assert service.send_chart(settings, db, report, photo, "<b>MOCK</b>", **options) == "duplicate"
    assert len(calls) == 1 and photo in calls[0]["body"]
    assert b'name="parse_mode"\r\n\r\nHTML' in calls[0]["body"]
    assert b"<b>MOCK</b>" in calls[0]["body"] and TOKEN.encode() not in calls[0]["body"]
    assert calls[0]["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert history_summary(db) == {"sent": 1}


@pytest.mark.parametrize(("http", "code"), [(401, "AUTHENTICATION_FAILED"), (403, "PERMISSION_DENIED"),
                                             (429, "RATE_LIMITED"), (None, "TRANSPORT_ERROR")])
def test_photo_failures_sanitized_and_retry_bounded(http, code, photo, monkeypatch, tmp_path):
    calls = []

    def request(*args):
        calls.append(args)
        if http is None:
            raise TimeoutError(TOKEN)
        return http, json.dumps({"ok": False, "description": TOKEN, "parameters": {"retry_after": 1}}).encode()

    monkeypatch.setattr(telegram.TelegramClient, "_request", request)
    monkeypatch.setattr(telegram.time, "sleep", lambda _: None)
    args = (TelegramSettings(True, TOKEN, 123, None), tmp_path / "history.sqlite3", {"source": "MOCK", "status": "MOCK"},
            photo, "MOCK")
    with pytest.raises(telegram.TelegramError, match=code) as error:
        service.send_chart(*args, kind="stock_chart", event_key="fixture")
    assert TOKEN not in str(error.value)
    assert len(calls) == (2 if http == 429 else 1)
    if http is None:
        assert error.value.uncertain
        assert service.send_chart(*args, kind="stock_chart", event_key="fixture") == "duplicate"


def test_contract_blocked_cannot_render_or_send(photo, tmp_path):
    report = {"source": "DNSE", "data_status": "CONTRACT_BLOCKED"}
    with pytest.raises(ValueError, match="CONTRACT_BLOCKED"):
        charts.backtest_figure(report)
    db = tmp_path / "history.sqlite3"
    with pytest.raises(ValueError, match="eligible MOCK"):
        service.send_chart(TelegramSettings(True, TOKEN, 123, None), db, report, photo, "test",
                           kind="stock_chart", event_key="fixture")
    assert not db.exists()


def test_telegram_chart_cli_requires_live_and_dispatches_mock(monkeypatch, capsys):
    from vietnam_stock_bot.notifications import cli

    monkeypatch.setattr(cli, "load_telegram_settings",
                        lambda: pytest.fail("The argument gate must run before reading settings"))
    with pytest.raises(SystemExit) as refused:
        cli.main(["chart", "--symbol", "FPT", "--mock"])
    assert refused.value.code == 2
    monkeypatch.setattr(cli, "load_telegram_settings", lambda: TelegramSettings(True, TOKEN, 123, None))
    monkeypatch.setattr(cli, "build", lambda args, _: ({"source": "MOCK"}, object(), "<b>MOCK</b>", "key"))
    monkeypatch.setattr(cli, "png_bytes", lambda _: b"fixture")
    calls = []
    monkeypatch.setattr(cli, "send_chart", lambda *args, **kwargs: calls.append((args, kwargs)) or "sent")
    assert cli.main(["chart", "--symbol", "FPT", "--mock", "--live"]) == 0
    assert calls[0][1] == {"kind": "stock_chart", "event_key": "key"}
    assert json.loads(capsys.readouterr().out)["status"] == "sent"
