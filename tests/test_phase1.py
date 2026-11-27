import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from vietnam_stock_bot.credentials import CredentialStorageError, save_dnse_credentials
from vietnam_stock_bot.settings import PROJECT_ROOT, load_settings, read_watchlist
from vietnam_stock_bot.storage.database import connect, initialize


@pytest.fixture
def local_folder():
    root = Path(__file__).parent / f"phase1-test-{uuid4().hex}"
    root.mkdir()
    try:
        yield root
    finally:
        for file in root.iterdir():
            file.unlink()
        root.rmdir()


def test_existing_configuration():
    settings = load_settings()
    assert settings.timezone.key == "Asia/Ho_Chi_Minh"
    assert settings.trading_enabled is False
    assert settings.providers == dict.fromkeys(("dnse", "ssi", "vnstock"), False)
    assert settings.watchlist["technology"] == ("FPT",)


@pytest.mark.parametrize("content", [
    "watchlist:\n  banking:\n    - bad code\n",
    "watchlist:\n  banking:\n    - ACB\n    - ACB\n",
    "watchlist:\n  banking: [ACB]\n",
])
def test_invalid_watchlist(local_folder, content):
    file = local_folder / "watchlist.yaml"
    file.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        read_watchlist(file)


@pytest.mark.parametrize("unsafe", ["TRADING_ENABLED", "dnse"])
def test_unsafe_configuration(local_folder, unsafe):
    path = local_folder / "application.toml"
    default = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    path.write_text(default.replace(f"{unsafe} = false", f"{unsafe} = true"), encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(path)


def test_database_constraints_and_watchlist_sync(local_folder):
    settings = replace(
        load_settings(), database=local_folder / "db.sqlite3",
        watchlist={"test": ("ACB",)}, watchlist_entries=None,
    )
    initialize(settings)
    initialize(settings)
    with closing(connect(settings.database)) as connection:
        assert connection.execute("SELECT count(*) FROM watchlist").fetchone() == (1,)
        assert connection.execute("SELECT count(*) FROM market_candles").fetchone() == (0,)
        symbol_id = connection.execute("SELECT id FROM symbols").fetchone()[0]
        sql = "INSERT INTO market_candles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        bar = (symbol_id, "dnse", "D1", 100, 200, 201, "unadjusted", 20, 22, 19, 21, 50)
        connection.execute(sql, bar)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(sql, bar)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(sql, (*bar[:3], 101, *bar[4:10], 23, 50))
        connection.rollback()
    initialize(replace(settings, watchlist={}))
    with closing(connect(settings.database)) as connection:
        assert connection.execute("SELECT count(*) FROM watchlist").fetchone() == (0,)


def test_credentials_are_validated_and_failures_are_sanitized(capsys, caplog):
    calls = []
    def writer(*args):
        calls.append(args)

    with pytest.raises(ValueError):
        save_dnse_credentials("", "test-secret", writer=writer)
    assert not calls
    save_dnse_credentials("test-key", "test-secret", writer=writer)
    assert len(calls) == 1

    def failing_writer(*args):
        raise RuntimeError(args[-1])

    with pytest.raises(CredentialStorageError) as error:
        save_dnse_credentials("test-key", "test-secret", writer=failing_writer)
    output = capsys.readouterr()
    assert "test-secret" not in str(error.value) + output.out + output.err + caplog.text


def test_startup_without_credentials(local_folder):
    config_path = local_folder / "application.toml"
    database = local_folder / "app.sqlite3"
    default = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    (local_folder / "watchlist.yaml").write_bytes((PROJECT_ROOT / "config/watchlist.yaml").read_bytes())
    config_path.write_text(
        default.replace("../data/vietnam_stock.sqlite3", database.name),
        encoding="utf-8",
    )
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH") if key in os.environ}
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "vietnam_stock_bot", "--config", str(config_path)],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Trading: disabled" in result.stdout
    assert "Credentials: not required" in result.stdout
    assert database.is_file()
