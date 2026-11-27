"""Offline tests for chronology, portfolio accounting and paper persistence."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from vietnam_stock_bot import simulation_cli
from vietnam_stock_bot.providers.dnse_data import load_sessions
from vietnam_stock_bot.settings import PROJECT_ROOT
from vietnam_stock_bot.signals.engine import RULE_VERSION
from vietnam_stock_bot.simulation.config import Rules
from vietnam_stock_bot.simulation.mock_series import _fixture, make_series
from vietnam_stock_bot.simulation.portfolio import Order, Portfolio
from vietnam_stock_bot.simulation.replay import MockSeries, metrics, replay
from vietnam_stock_bot.simulation.storage import save_backtest

AS_OF = datetime.fromisoformat("2026-11-27T16:00:00+07:00")
START = date(2026, 8, 7)
NOW = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)
SET = Rules(
    initial_cash_vnd=200_000, max_weight_bps=10_000, buy_fee_bps=100,
    sell_fee_bps=100, sell_tax_bps=50, slippage_bps=100,
)
KEY = "HOSE:FPT"
CALENDAR = PROJECT_ROOT / "config/hose-sessions.csv"


@pytest.fixture(scope="module")
def sample():
    sessions = load_sessions(CALENDAR)
    return MockSeries("FPT", "HOSE", sessions, _fixture(sessions, "FPT"))


def order(side, due, volume=1000):
    return Order(KEY, "HOSE", side, NOW, due, volume, "fixture")


def test_realized_and_unrealized_costs_and_settlement():
    portfolio = Portfolio(SET)
    buy, error = portfolio.execute(order("BUY", 12), session=12, at=NOW + timedelta(days=1),
                                   opening=1000, marks={})
    assert error is None
    assert (buy["shares"], buy["fill_vnd"], buy["fee_vnd"], buy["cost_basis_vnd"]) == (100, 1010, 1010, 102010)
    assert portfolio.cash == 97990
    assert portfolio.snapshot({KEY: 1050})["unrealized_pnl_vnd"] == 2990
    assert portfolio.execute(order("SELL", 13), session=13, at=NOW + timedelta(days=2),
                             opening=1100, marks={KEY: 1100})[1] == "SHARES_UNSETTLED"
    sell, error = portfolio.execute(order("SELL", 14), session=14, at=NOW + timedelta(days=3),
                                    opening=1100, marks={KEY: 1100})
    assert error is None
    assert (sell["shares"], sell["fill_vnd"], sell["fee_vnd"], sell["tax_vnd"]) == (100, 1089, 1089, 545)
    assert portfolio.realized == 5256 and portfolio.costs == 4744
    assert portfolio.snapshot({})["equity_vnd"] == 205256
    assert portfolio.snapshot({})["unsettled_cash_vnd"] == 107266
    assert portfolio.cash == 97990
    portfolio.settle("HOSE", 16)
    assert portfolio.cash == 205256
    assert portfolio.execute(order("SELL", 16), session=16, at=NOW + timedelta(days=4),
                             opening=1000, marks={})[1] == "NO_POSITION"


@pytest.mark.parametrize(("side", "opening", "cash", "timestamp", "expected"), [
    ("BUY", 1000, 999, NOW + timedelta(days=1), "INSUFFICIENT_CASH"),
    ("BUY", None, 200000, NOW + timedelta(days=1), "OPEN_UNAVAILABLE_OR_SUSPENDED"),
    ("BUY", 1000, 200000, NOW, "ORDER_OUTSIDE_EXECUTION_SESSION"),
    ("SELL", 1100, 200000, NOW + timedelta(days=1), "NO_POSITION"),
])
def test_rejected_orders_do_not_change_portfolio(side, opening, cash, timestamp, expected):
    wallet = Portfolio(replace(SET, initial_cash_vnd=cash))
    assert wallet.execute(order(side, 1), session=1, at=timestamp, opening=opening, marks={}) == (None, expected)
    assert wallet.cash == cash and not wallet.positions


def test_position_weight_and_sell_liquidity_are_enforced():
    wallet = Portfolio(replace(SET, max_weight_bps=5000))
    assert wallet.execute(order("BUY", 1), session=1, at=NOW + timedelta(days=1),
                          opening=1000, marks={})[1] == "LOT_WEIGHT_OR_LIQUIDITY_LIMIT"
    wallet = Portfolio(SET)
    wallet.execute(order("BUY", 1), session=1, at=NOW + timedelta(days=1), opening=1000, marks={})
    assert wallet.execute(order("SELL", 3, 20), session=3, at=NOW + timedelta(days=3), opening=1100,
                          marks={KEY: 1100})[1] == "INSUFFICIENT_LIQUIDITY"
    assert wallet.positions[KEY].shares == 100


def test_replay_is_reproducible_and_uses_original_strategy(sample):
    result = replay([sample], Rules(), start=START, as_of=AS_OF)
    assert result == replay([sample], Rules(), start=START, as_of=AS_OF)
    assert result["source"] == "MOCK" and result["strategy_version"] == RULE_VERSION
    assert result["executions"]
    assert all(event["rule_version"] == RULE_VERSION for event in result["signal_events"])
    fills = {row["order_id"]: row for row in result["executions"]}
    for row in result["orders"]:
        if row["status"] == "FILLED":
            fill = fills[row["order_id"]]
            assert datetime.fromisoformat(fill["executed_at"]) > datetime.fromisoformat(row["signaled_at"])
            day = datetime.fromisoformat(fill["executed_at"]).date()
            assert fill["reference_open_vnd"] == sample.bars[day].open_vnd
        if row["side"] == "SELL":
            assert row["reason"] == "CLOSE_BELOW_PRIOR_LOW20"
    first = next(day for day in sorted(sample.sessions) if day >= START)
    last = max(day for day in sample.sessions if sample.sessions[day][1] <= AS_OF)
    expected = 100 * (sample.bars[last].close_vnd / sample.bars[first].open_vnd - 1)
    assert result["metrics"]["buy_and_hold_return_pct"] == pytest.approx(expected)


def test_open_and_signal_do_not_consume_the_future_close(sample):
    full = replay([sample], Rules(), start=START, as_of=AS_OF)
    order_event = next(row for row in full["orders"] if row["status"] == "FILLED")
    cutoff = datetime.fromisoformat(order_event["attempted_at"])
    day = cutoff.date()
    bars = dict(sample.bars)
    bars[day] = replace(bars[day], close_vnd=-1, volume_shares=-1)
    result = replay([sample], Rules(), start=START, as_of=cutoff)
    changed = replay([replace(sample, bars=bars)], Rules(), start=START, as_of=cutoff)
    assert result == changed
    assert result["executions"][0]["executed_at"] == cutoff.isoformat()
    at_signal_only = replay([sample], Rules(), start=START, as_of=datetime.fromisoformat(order_event["signaled_at"]))
    assert not at_signal_only["executions"] and at_signal_only["open_orders"]


def test_missing_execution_open_and_history_gap_are_rejected(sample):
    full = replay([sample], Rules(), start=START, as_of=AS_OF)
    first_fill = full["executions"][0]
    cutoff = datetime.fromisoformat(first_fill["executed_at"])
    bars = dict(sample.bars)
    del bars[cutoff.date()]
    result = replay([replace(sample, bars=bars)], Rules(), start=START,
                    as_of=sample.sessions[cutoff.date()][1])
    assert result["orders"][0]["error"] == "OPEN_UNAVAILABLE_OR_SUSPENDED"
    assert not result["executions"]
    assert result["data_status"] == "INCOMPLETE"
    assert result["metrics"]["buy_and_hold_return_pct"] is None
    assert result["chart_points"][-1]["status"] == "NO_DATA"


def test_declared_suspension_blocks_execution_even_when_fixture_has_prices(sample):
    full = replay([sample], Rules(), start=START, as_of=AS_OF)
    day = datetime.fromisoformat(full["executions"][0]["executed_at"]).date()
    suspended = replace(sample, suspended_sessions=frozenset({day}))
    result = replay([suspended], Rules(), start=START, as_of=sample.sessions[day][1])
    assert result["orders"][0]["error"] == "OPEN_UNAVAILABLE_OR_SUSPENDED"
    assert result["chart_points"][-1]["status"] == "SUSPENDED"
    assert not result["executions"]


def test_independent_metrics_and_no_trades():
    fills = [{"side": "SELL", "realized_pnl_vnd": pnl} for pnl in (20, 10, -15, 0)]
    curve = [{"at": str(index), "equity_vnd": amount} for index, amount in enumerate((100, 120, 90, 115))]
    outcome = metrics(100, 115, fills, curve, 4, 12.0)
    assert outcome["total_return_pct"] == 15
    assert outcome["max_drawdown_pct"] == 25 and outcome["win_rate_pct"] == 50
    assert outcome["profit_factor"] == 2 and outcome["number_of_trades"] == 4
    assert outcome["average_win_vnd"] == 15 and outcome["average_loss_vnd"] == -15
    assert outcome["total_transaction_costs_vnd"] == 4 and outcome["buy_and_hold_return_pct"] == 12
    empty = metrics(100, 100, [], [], 0, None, False)
    assert empty["win_rate_pct"] is None and empty["profit_factor"] is None and empty["final_equity_vnd"] is None
    assert metrics(100, 120, fills[:1], curve, 0, 0)["profit_factor"] is None
    assert metrics(100, None, [], [{"at": "x", "equity_vnd": None}], 0, None)["max_drawdown_pct"] is None


def test_research_threshold_has_separate_version(sample):
    baseline = replay([sample], Rules(), start=START, as_of=AS_OF)
    alternate = replay([sample], Rules(), start=START, as_of=AS_OF, volume_confirmation=3)
    assert baseline["strategy_version"] == RULE_VERSION
    assert alternate["strategy_version"] == f"{RULE_VERSION}:volume=3"
    assert baseline["executions"] and not alternate["executions"]


def test_asset_calendars_and_portfolio_replay_isolate_upcom():
    entries = [{"symbol": name, "exchange": exchange}
               for name, exchange in (("FPT", "HOSE"), ("HPG", "HOSE"), ("VEA", "UPCOM"), ("ACV", "UPCOM"))]
    series, excluded = make_series(entries, CALENDAR, AS_OF)
    assert {item["symbol"] for item in excluded} == {"VEA", "ACV"}
    result = replay(series, Rules(), start=START, as_of=AS_OF)
    assert set(result["instruments"]) == {"HOSE:FPT", "HOSE:HPG"}
    assert {row["instrument"] for row in result["chart_points"]} == set(result["instruments"])


@pytest.fixture
def simulation_folder():
    path = PROJECT_ROOT / "tests" / f"simulation-{uuid4().hex}"
    path.mkdir()
    config = path / "application.toml"
    base = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    config.write_text(base.replace("../data/vietnam_stock.sqlite3", "market.sqlite3"), encoding="utf-8")
    (path / "watchlist.yaml").write_text(
        "- symbol: FPT\n  exchange: HOSE\n  enabled: true\n  priority: high\n  group: tech\n"
        "- symbol: ACV\n  exchange: UPCOM\n  enabled: true\n  priority: high\n  group: aviation\n",
        encoding="utf-8",
    )
    try:
        yield path, config
    finally:
        for child in path.iterdir():
            child.unlink()
        path.rmdir()


def test_paper_can_advance_and_deduplicates_executions(simulation_folder, capsys, monkeypatch):
    from vietnam_stock_bot.providers.dnse_client import DnseClient
    from vietnam_stock_bot.notifications.telegram import TelegramClient

    for cls in (DnseClient, TelegramClient):
        monkeypatch.setattr(cls, "_request", lambda *_: pytest.fail("Unexpected API call"))
    path, config = simulation_folder

    def call(command, *arguments):
        assert simulation_cli.main("paper", [command, "--config", str(config), *arguments]) == 0
        return json.loads(capsys.readouterr().out)

    call("init", "--start", START.isoformat(), "--as-of", AS_OF.isoformat())
    assert call("status")["portfolio"]["cash_vnd"] == 100_000_000
    first = (AS_OF - timedelta(days=1)).isoformat()
    assert call("run", "--mock", "--as-of", first)["saved"] is True
    assert call("run", "--mock", "--as-of", AS_OF.isoformat())["saved"] is True
    assert call("run", "--mock", "--as-of", AS_OF.isoformat())["saved"] is False
    history = call("history")
    assert history["executions"]
    assert call("positions")["closed"]
    with closing(sqlite3.connect(path / "market.simulation.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM paper_runs").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM paper_executions").fetchone()[0] == len(history["executions"])
    assert not (path / "market.sqlite3").exists()
    with pytest.raises(ValueError, match="only accepts MOCK"):
        save_backtest(path / "market.simulation.sqlite3", {"source": "DNSE"})
