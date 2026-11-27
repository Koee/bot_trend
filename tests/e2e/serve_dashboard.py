"""Run an isolated dashboard for Playwright without reading production databases."""

import argparse
from dataclasses import asdict, replace
from datetime import datetime
from uuid import uuid4

from vietnam_stock_bot.dashboard import make_server
from vietnam_stock_bot.dashboard_data import Dashboard
from vietnam_stock_bot.settings import PROJECT_ROOT, load_settings
from vietnam_stock_bot.signals.engine import RULE_VERSION
from vietnam_stock_bot.simulation.config import load_rules
from vietnam_stock_bot.simulation.replay import EXECUTION_VERSION
from vietnam_stock_bot.simulation.storage import create_account, save_backtest, save_paper
from vietnam_stock_bot.simulation_cli import _run
from vietnam_stock_bot.storage.watchlist import sync_watchlist

AS_OF = datetime.fromisoformat("2026-11-27T16:00:00+07:00")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    root = PROJECT_ROOT / "reports/private"
    root.mkdir(parents=True, exist_ok=True)
    folder = root / f"dashboard-e2e-{uuid4().hex}"
    folder.mkdir()
    try:
        settings = replace(load_settings(), database=folder / "test.sqlite3")
        sync_watchlist(settings)
        sessions = PROJECT_ROOT / "config/hose-sessions.csv"
        configuration = {
            "start": "2026-11-01", "instruments": [{"symbol": "FPT", "exchange": "HOSE"}],
            "watchlist_source": "sqlite", "source": "MOCK", "strategy_version": RULE_VERSION,
            "execution_version": EXECUTION_VERSION, "lookback": settings.history_lookback_sessions,
            "rules": asdict(load_rules(PROJECT_ROOT / "config/simulation.toml")),
        }
        path = settings.database.with_suffix(".simulation.sqlite3")
        report = _run(configuration, sessions, AS_OF)
        save_backtest(path, report)
        create_account(path, "practice", configuration)
        save_paper(path, "practice", AS_OF.isoformat(), report)
        dashboard = Dashboard(settings, sessions=sessions, contract=PROJECT_ROOT / "config/dnse-contract.toml",
                              clock=lambda: AS_OF)
        with make_server(args.port, dashboard, test_fixture=True) as server:
            print(f"TEST ONLY http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()


if __name__ == "__main__":
    main()
