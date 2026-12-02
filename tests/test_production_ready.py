"""Offline tests for private commands and process locking."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from vietnam_stock_bot import windows_app
from vietnam_stock_bot.notifications import assistant
from vietnam_stock_bot.notifications.config import TelegramSettings
from vietnam_stock_bot.settings import PROJECT_ROOT, WatchEntry

NOW = datetime(2026, 11, 27, 8, tzinfo=timezone.utc)


def message(command="/market", **changes):
    return {"update_id": 1, "message": {"chat": {"id": 123, "type": "private"},
            "from": {"id": 123, "is_bot": False}, "date": int(NOW.timestamp()), "text": command} | changes}


@pytest.mark.parametrize("changes", [
    {"chat": {"id": 123, "type": "group"}},
    {"from": {"id": 124, "is_bot": False}},
    {"from": {"id": True, "is_bot": False}},
    {"forward_origin": {}},
    {"date": 1},
])
def test_rejects_unverified_message(changes):
    text, reason = assistant.authorized(message(**changes),123,123,NOW)
    assert text is None and reason


@pytest.fixture
def directory():
    folder=PROJECT_ROOT/"tests"/("production-test-"+uuid4().hex)
    folder.mkdir()
    try:
        yield folder
    finally:
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()


def test_poll_persists_offset_and_never_replies_to_another_user(directory,monkeypatch):
    sent=[]
    client=SimpleNamespace(get_updates=lambda offset: [
        message("/market", **{"from":{"id":124,"is_bot":False}}),
        message("/market")|{"update_id":2},
    ])
    monkeypatch.setattr(assistant,"list_watchlist",lambda settings:("SQLite",[]))
    monkeypatch.setattr(assistant,"send_notice",lambda *args,**kw: sent.append(kw["event_key"]) or "sent")
    device=TelegramSettings(True,"123:fixture_token",123)
    db=directory/"assistant.sqlite3"
    assert assistant.poll_once(client,device,123,object(),NOW,db)==1
    assert assistant.poll_once(client,device,123,object(),NOW,db)==0
    assert len(sent)==1


@pytest.mark.parametrize("text", ["/market","/watchlist","/analysis FPT","/news FPT","/valuation FPT",
                                 "/compare FPT HPG","/risk","/chart FPT 30","/ask FPT P/E?"])
def test_dispatch_supported_commands(monkeypatch,text):
    entries=[WatchEntry(t,"HOSE","test",True) for t in ("FPT","HPG")]
    monkeypatch.setattr(assistant,"list_watchlist",lambda settings:("SQLite",entries))
    monkeypatch.setattr(assistant,"company",lambda *args:{
        "symbol":args[1],"analysis":{"summary":"fixture"},"source_refs":[],"news":[],
        "valuation":{"metrics":[],"status":"INSUFFICIENT_DATA"},"data_completeness":{"financial":"NO_DATA"},
    })
    monkeypatch.setattr(assistant,"answer",lambda *args:{
        "facts":["fixture"],"inference":"fixture","scenarios":[],"references":[],
    })
    assert assistant.dispatch(text,object(),NOW) is not None
    assert assistant.dispatch("/shell dir",object(),NOW) is None


def test_windows_lock_excludes_second_owner(directory,monkeypatch):
    pytest.importorskip("msvcrt")
    monkeypatch.setattr(windows_app,"BASE",directory)
    assert windows_app.active() is False
    with windows_app.app_lock("dashboard"):
        assert windows_app.active() is True
    assert windows_app.active() is False
