"""Offline fixtures for DNSE reference diagnostics and data gates."""

import json
from urllib.parse import parse_qs

import pytest

from vietnam_stock_bot import dnse_cli
from vietnam_stock_bot.credentials import DnseCredentials
from vietnam_stock_bot.providers.dnse_auth import sign_read_request
from vietnam_stock_bot.providers.dnse_client import DnseClient, DnseError
from vietnam_stock_bot.providers.dnse_reference import execute, inspect, request_for

WATCH = {"ACV": "UPCOM", "FPT": "HOSE", "VEA": "UPCOM"}
STAMP = "2026-11-26 14:45:00.960"


def test_local_plans_ignore_credentials(monkeypatch, capsys):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: pytest.fail("credentials loaded"))
    assert dnse_cli.main(["reference", "instruments", "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["watchlist"]) == 17 and plan["watchlist"]["VEA"] == "UPCOM"
    assert plan["request_sent"] is False
    assert len(parse_qs(plan["query"])["symbol"][0].split(",")) == 17
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(["reference", "working-dates", "--live"])
    assert "response schema unverified" in capsys.readouterr().err
    assert dnse_cli.main(["permissions"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["local_persistent_storage"] == result["telegram"] == "CONTRACT_BLOCKED"


def test_instrument_results_identify_missing_or_mismatched_venues():
    result = inspect("instruments", {"data": [
        {"symbol": "VEA", "securityGroupId": "ST", "marketId": "UPX"},
        {"symbol": "FPT", "securityGroupId": "ST", "marketId": "UPX"},
    ], "page": 1, "pageSize": 100, "total": 2}, WATCH, "", "HOSE", 0)
    assert {row["symbol"]: row["status"] for row in result["rows"]} == {
        "ACV": "MISSING", "FPT": "MISMATCH", "VEA": "MATCH",
    }


def test_session_and_close_preserve_documented_scope_and_raw_values():
    result = inspect("session", {"tradingSessions": [
        {"marketId": "UPX", "tscProdGrpId": "UPX", "boardId": "G1",
         "tradingSessionId": "99", "eventId": "AB2", "time": STAMP},
    ]}, WATCH, "", "UPCOM", 0)
    assert result["rows"][0]["eventId"] == "AB2"
    payload = {"prices": [{"symbol": "FPT", "marketId": "STO", "boardId": "G1",
                           "closePrice": 27, "time": STAMP}]}
    assert inspect("close", payload, WATCH, "FPT", "HOSE", 0)["rows"][0]["unit"] == "UNVERIFIED"
    with pytest.raises(DnseError, match="Closed Price scope"):
        inspect("close", payload, WATCH, "FPT", "UPCOM", 0)


def test_actions_signing_never_uses_an_account_endpoint():
    path, query = request_for("actions", WATCH, "FPT", "HOSE", 0)
    assert path == "/market/corporate-actions" and query == "pageIndex=0&pageSize=100"
    keys = DnseCredentials("fixture", "mock-secret", "env")
    with pytest.raises(ValueError, match="read-only path"):
        sign_read_request(keys, "/accounts/123/orders", query="", date_header="X-Aux-Date", sign_query=False)


def test_reference_one_attempt_and_filters_action_rows(monkeypatch):
    keys = DnseCredentials("fixture", "mock-secret", "env")
    client = DnseClient(keys, date_header="X-Aux-Date", sign_query=False, retries=0)
    path, query = request_for("actions", WATCH, "FPT", "HOSE", 0)
    requests = []

    def get(path, query, headers):
        requests.append(path)
        assert "X-Signature" in headers
        return 200, None, json.dumps({
            "corporateActions": [
                {"symbol": "FPT", "exDate": "2026-11-27", "recordDate": "2026-11-30",
                 "processDate": "", "name": "Fixture"},
            ], "pagination": {"pageIndex": 0, "pageSize": 100, "totalRecords": 1},
        }).encode()

    monkeypatch.setattr(client, "_get", get)
    result = execute(client, "actions", path, query, WATCH, "FPT", "HOSE", 0)
    assert requests == [path] and result["scope"] == "upcoming_or_ongoing"
    assert "fixture" not in json.dumps(result)
