"""Offline incremental DNSE planning and rollback tests."""

from datetime import date, datetime
from dataclasses import replace
from uuid import uuid4

import pytest

from vietnam_stock_bot import dnse_cli
from vietnam_stock_bot.dnse_update import apply_batches, get_plan, plan_update, venue_sessions
from vietnam_stock_bot.providers.dnse_client import DnseError
from vietnam_stock_bot.providers.dnse_data import normalize_rows
from vietnam_stock_bot.settings import PROJECT_ROOT, load_settings
from vietnam_stock_bot.storage.database import StoredCandleConflict, read_dnse_daily, save_dnse_daily

NOW = datetime.fromisoformat("2026-11-27T14:00:00+07:00")
CONTRACT = {"price_basis": "adjusted", "price_unit": "VND", "timestamp_anchor": "session_open"}


@pytest.fixture
def settings():
    folder = PROJECT_ROOT / "tests" / f"incremental-{uuid4().hex}"
    folder.mkdir()
    try:
        yield replace(load_settings(), database=folder / "test.sqlite3")
    finally:
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()


def test_empty_database_plan_is_bounded_and_uses_only_closed_sessions(settings):
    sessions = venue_sessions(PROJECT_ROOT / "config", "HOSE")
    plan = get_plan(settings, sessions, symbol="FPT", exchange="HOSE", basis=None, now=NOW)
    assert plan["coverage"] == "NO_DATA"
    assert plan["latest_closed"] == date(2026, 11, 26)
    assert plan["report_start"] == date(2026, 11, 21)
    assert len(plan["missing_sessions"]) == 200
    assert all(0 < len(batch) <= 10 for batch in plan["batches"])
    assert {day for batch in plan["batches"] for day in batch} == set(plan["missing_sessions"])
    assert not settings.database.exists()


def test_gaps_and_staleness_plan_bounded_overlap_and_audit():
    sessions = venue_sessions(PROJECT_ROOT / "config", "HOSE")
    expected = [day for day, (_, close) in sessions.items() if close <= NOW][-5:]
    rows = [saved(sessions, day) for day in expected[:-1] if day != expected[1]]
    options = dict(basis="adjusted", now=NOW, target=5, report_days=7)
    plan = plan_update(sessions, rows, **options)
    assert plan["coverage"] == "STALE"
    assert plan["batches"] == [[expected[-2], expected[-1]], [expected[1], expected[2]]]
    assert plan_update(sessions, [saved(sessions, day) for day in expected], **options)["batches"] == []
    with pytest.raises(DnseError, match="Audit"):
        plan_update(sessions, rows, audit=2, **options)
    assert plan_update(sessions, [saved(sessions, day) for day in expected], audit=2,
                       **options)["batches"] == [expected[-2:]]


def saved(sessions, day):
    opening, closing = sessions[day]
    return dict(opened_at_utc=int(opening.timestamp()), closed_at_utc=int(closing.timestamp()),
                open_vnd=100, high_vnd=110, low_vnd=90, close_vnd=100, volume_shares=1,
                price_basis="adjusted")


def test_mixed_price_bases_and_duplicate_dates_do_not_count():
    sessions = venue_sessions(PROJECT_ROOT / "config", "HOSE")
    row = saved(sessions, date(2026, 11, 26))
    options = dict(now=NOW, target=200, report_days=7)
    with pytest.raises(DnseError, match="MULTIPLE_PRICE_BASES"):
        plan_update(sessions, [row, row | {"price_basis": "unadjusted"}], basis=None, **options)
    with pytest.raises(DnseError, match="INVALID_STORED_SESSION"):
        plan_update(sessions, [row, row], basis="adjusted", **options)


def test_incremental_revision_rolls_back_insert_and_keeps_old_values(settings):
    sessions = venue_sessions(PROJECT_ROOT / "config", "HOSE")
    older, recent = date(2026, 11, 25), date(2026, 11, 26)

    def raw(day, close):
        return (int(sessions[day][0].timestamp()), 100, 110, 90, close, 1)

    original = normalize_rows([raw(recent, 100)], {recent: sessions[recent]}, CONTRACT, NOW)
    save_dnse_daily(settings.database, "FPT", "HOSE", "adjusted", original, NOW)

    class Client:
        def history(self, symbol, start, end):
            assert symbol == "FPT" and start < end
            return [raw(older, 100), raw(recent, 101)]

    with pytest.raises(StoredCandleConflict):
        apply_batches(settings, sessions, {"batches": [[older, recent]]}, CONTRACT, Client(),
                      symbol="FPT", exchange="HOSE", max_batches=1, clock=lambda: NOW)
    rows = read_dnse_daily(settings.database, "FPT", "HOSE")
    assert len(rows) == 1 and rows[0]["close_vnd"] == 100
    assert read_dnse_daily(settings.database, "FPT", "UPCOM") == []
    assert read_dnse_daily(settings.database, "HPG", "HOSE") == []


def test_local_plan_and_gate_do_not_read_credentials(monkeypatch, capsys):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: pytest.fail("credential read"))
    monkeypatch.setattr(dnse_cli, "datetime", type("Clock", (), {"now": staticmethod(lambda _: NOW)}))
    assert dnse_cli.main(["update", "--plan"]) == 0
    assert "CONTRACT_BLOCKED" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(["update", "--live"])
    assert "storage_provider_reference" in capsys.readouterr().err


def test_upcom_never_falls_back_to_hose_and_annual_files_validate(settings):
    folder = settings.database.parent
    (folder / "hose-sessions-2026.csv").write_text(
        "session_date,opened_at,closed_at\n"
        "2026-01-05,2026-01-05T09:00:00+07:00,2026-01-05T15:00:00+07:00\n",
        encoding="utf-8",
    )
    assert len(venue_sessions(folder, "HOSE")) == 1
    with pytest.raises(DnseError, match="VENUE_CALENDAR_NOT_VERIFIED: UPCOM"):
        venue_sessions(folder, "UPCOM")
    (folder / "hose-sessions-2027.csv").write_text(
        (folder / "hose-sessions-2026.csv").read_text(encoding="utf-8"), encoding="utf-8",
    )
    with pytest.raises(DnseError, match="calendar year"):
        venue_sessions(folder, "HOSE")
