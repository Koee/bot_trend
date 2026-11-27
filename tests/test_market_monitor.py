"""Phase 3A watchlist persistence and offline quote regression coverage."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from vietnam_stock_bot import monitor_cli
from vietnam_stock_bot.market.monitor import DataStatus, overview_row
from vietnam_stock_bot.settings import PROJECT_ROOT, load_settings
from vietnam_stock_bot.storage.database import initialize
from vietnam_stock_bot.storage.watchlist import WatchEntry

NOW = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)
QUOTE = {"price": 11_000, "previous_close": 10_000, "volume": 5_000, "timestamp": NOW}
ENTRY = WatchEntry("FPT", "HOSE", "research", True)


@pytest.fixture
def local_config():
    root = PROJECT_ROOT / "tests" / f"monitor-test-{uuid4().hex}"
    root.mkdir()
    config = root / "application.toml"
    yaml = root / "watchlist.yaml"
    yaml.write_text("watchlist:\n  technology:\n    - FPT\n", encoding="utf-8")
    text = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    config.write_text(text.replace("../data/vietnam_stock.sqlite3", "practice.sqlite3"), encoding="utf-8")
    try:
        yield config
    finally:
        for file in root.iterdir():
            file.unlink()
        root.rmdir()


def call(config, section, command, *args):
    return monitor_cli.main(section, [command, *args, "--config", str(config)])


def test_watchlist_mutations_persist_across_startup_and_do_not_change_yaml(local_config, capsys):
    original = (local_config.parent / "watchlist.yaml").read_bytes()
    assert call(local_config, "watchlist", "list") == 0
    initial = json.loads(capsys.readouterr().out)
    assert initial["source"] == "yaml" and initial["entries"][0]["exchange"] is None
    assert not load_settings(local_config).database.exists()

    assert call(local_config, "watchlist", "add", "--symbol", "fpt", "--exchange", "hose",
                "--group", "research") == 0
    assert call(local_config, "watchlist", "add", "--symbol", "VCB", "--exchange", "HOSE",
                "--group", "banking") == 0
    assert call(local_config, "watchlist", "disable", "--symbol", "VCB") == 0
    assert call(local_config, "watchlist", "move", "--symbol", "VCB", "--group", "research") == 0
    initialize(load_settings(local_config))
    capsys.readouterr()
    assert call(local_config, "watchlist", "list") == 0
    items = json.loads(capsys.readouterr().out)
    assert items == {"source": "sqlite", "entries": [
        {"symbol": "FPT", "exchange": "HOSE", "group": "research", "enabled": True},
        {"symbol": "VCB", "exchange": "HOSE", "group": "research", "enabled": False},
    ]}

    assert call(local_config, "watchlist", "enable", "--symbol", "VCB") == 0
    capsys.readouterr()
    call(local_config, "watchlist", "list")
    assert all(item["enabled"] for item in json.loads(capsys.readouterr().out)["entries"])
    for ticker in ("FPT", "VCB"):
        assert call(local_config, "watchlist", "remove", "--symbol", ticker) == 0
    initialize(load_settings(local_config))
    capsys.readouterr()
    call(local_config, "watchlist", "list")
    assert json.loads(capsys.readouterr().out) == {"source": "sqlite", "entries": []}
    assert (local_config.parent / "watchlist.yaml").read_bytes() == original


@pytest.mark.parametrize(("symbol", "exchange", "group"), [
    ("FPT!", "HOSE", "research"), ("FPT", "NYSE", "research"), ("FPT", "HOSE", "Bad Group"),
])
def test_invalid_watchlist_input(local_config, symbol, exchange, group):
    with pytest.raises(SystemExit, match="1"):
        call(local_config, "watchlist", "add", "--symbol", symbol, "--exchange", exchange, "--group", group)
    assert not load_settings(local_config).database.exists()


def test_duplicate_symbol_exchange_rejected_across_groups(local_config, capsys):
    call(local_config, "watchlist", "add", "--symbol", "HPG", "--exchange", "HOSE", "--group", "steel")
    with pytest.raises(SystemExit, match="1"):
        call(local_config, "watchlist", "add", "--symbol", "hpg", "--exchange", "hose", "--group", "research")
    assert "already in watchlist" in capsys.readouterr().err


def test_mock_overview_has_no_database_writes(local_config, capsys):
    settings = load_settings(local_config)
    initialize(settings)
    before = settings.database.read_bytes()
    assert call(local_config, "market", "overview", "--mock") == 0
    result = json.loads(capsys.readouterr().out)
    row = result["rows"][0]
    assert result["mode"] == row["provider"] == row["data_status"] == "MOCK"
    assert row["change_percent"] == 1.0 and row["company_name"] is None
    assert settings.database.read_bytes() == before
    with closing(sqlite3.connect(settings.database)) as conn:
        assert conn.execute("SELECT count(*) FROM market_candles").fetchone() == (0,)


def test_market_health_shows_real_contract_gate_without_io(local_config, capsys):
    assert call(local_config, "market", "health") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == result["rows"][0]["data_status"] == "CONTRACT_BLOCKED"
    assert result["rows"][0]["latest_price_vnd"] is None
    assert not load_settings(local_config).database.exists()


@pytest.mark.parametrize(("quote", "kwargs", "status"), [
    (QUOTE, {}, DataStatus.VALID),
    (QUOTE, {"mock": True}, DataStatus.MOCK),
    (QUOTE | {"previous_close": 0}, {}, DataStatus.INVALID),
    (QUOTE | {"price": "11000"}, {}, DataStatus.INVALID),
    (QUOTE | {"timestamp": NOW + timedelta(seconds=1)}, {}, DataStatus.INVALID),
    (QUOTE | {"timestamp": NOW - timedelta(minutes=16)}, {}, DataStatus.STALE),
    (None, {}, DataStatus.NO_DATA),
    (None, {"provider_available": False}, DataStatus.PROVIDER_UNAVAILABLE),
    (None, {"provider_available": False, "contract_ready": False}, DataStatus.CONTRACT_BLOCKED),
])
def test_data_health(quote, kwargs, status):
    row = overview_row(ENTRY, quote, now=NOW, **({"mock": False} | kwargs))
    assert row["data_status"] == status
    if status in {DataStatus.VALID, DataStatus.MOCK, DataStatus.STALE}:
        assert row["change_percent"] == 10 and row["change_vnd"] == 1000
        assert row["data_mode"] == ("MOCK" if kwargs.get("mock") else "LIVE")
    else:
        assert row["latest_price_vnd"] is None and row["change_percent"] is None


def test_structured_sync_retains_and_disables_old_watchlist(local_config):
    from vietnam_stock_bot.storage.watchlist import sync_watchlist, list_watchlist

    legacy = load_settings(local_config)
    initialize(legacy)
    yaml = local_config.parent / "watchlist.yaml"
    yaml.write_text(
        "- symbol: VEA\n  exchange: UPCOM\n  enabled: true\n  priority: high\n  group: BuildingMaterials\n",
        encoding="utf-8",
    )
    settings = load_settings(local_config)
    initialize(settings)
    assert sync_watchlist(settings) == sync_watchlist(settings) == 1
    source, entries = list_watchlist(settings)
    assert source == "sqlite"
    assert {entry.symbol: (entry.exchange, entry.enabled, entry.priority, entry.group) for entry in entries} == {
        "FPT": (None, False, "normal", "technology"),
        "VEA": ("UPCOM", True, "high", "building_materials"),
    }
    with closing(sqlite3.connect(settings.database)) as db:
        assert db.execute("SELECT count(*) FROM market_candles").fetchone()[0] == 0


@pytest.mark.parametrize("edit", [
    lambda text: text.replace("enabled: true", "enabled: yes"),
    lambda text: text.replace("exchange: HOSE", "exchange: NYSE"),
    lambda text: text.replace("priority: high", "priority: urgent"),
    lambda text: text + text,
])
def test_structured_watchlist_rejects_invalid_or_duplicate_entries(local_config, edit):
    seed = "- symbol: FPT\n  exchange: HOSE\n  enabled: true\n  priority: high\n  group: Technology\n"
    (local_config.parent / "watchlist.yaml").write_text(edit(seed), encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(local_config)
