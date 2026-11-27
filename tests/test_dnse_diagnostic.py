"""Offline coverage for the isolated DNSE diagnostic CLI."""

import json
from urllib.parse import parse_qs
from uuid import uuid4

import pytest

from vietnam_stock_bot import dnse_cli, dnse_diagnostic
from vietnam_stock_bot.credentials import CredentialConfigurationError, DnseCredentials
from vietnam_stock_bot.providers.dnse_client import DnseClient
from vietnam_stock_bot.settings import PROJECT_ROOT

CONTRACT = PROJECT_ROOT / "config/dnse-contract.toml"
SESSIONS = PROJECT_ROOT / "config/hose-sessions.csv"
ARGS = [
    "diagnose", "--live", "--contract", str(CONTRACT), "--sessions", str(SESSIONS),
]
VALID = (
    b'{"t":[1795564800],"o":[79.1234567890123456789],"h":[80],'
    b'"l":[78],"c":[79],"v":[100],"nextTime":0,"debug":"fixture-secret"}'
)


@pytest.fixture
def isolate(monkeypatch):
    def credentials(*, source):
        assert source == "env"
        return DnseCredentials("env", "fixture-key", "fixture-secret")

    def no_database(*args, **kwargs):
        pytest.fail("Diagnostic touched application settings or SQLite")

    monkeypatch.setattr(dnse_diagnostic, "load_dnse_credentials", credentials)
    monkeypatch.setattr(dnse_cli, "load_settings", no_database)
    monkeypatch.setattr(dnse_cli, "save_dnse_daily", no_database)
    monkeypatch.setattr(dnse_cli, "read_dnse_daily", no_database)


def test_hpg_historical_diagnostic_and_save_guard(isolate, monkeypatch, capsys):
    def request(self, query, headers):
        arguments = parse_qs(query)
        assert arguments["symbol"] == ["HPG"]
        return 200, None, VALID

    monkeypatch.setattr(DnseClient, "_request", request)
    assert dnse_cli.main([*ARGS, "--symbol", "HPG", "--end-session", "2026-07-24"]) == 0
    assert json.loads(capsys.readouterr().out)["symbol"] == "HPG"
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main([*ARGS, "--save"])
    assert "raw diagnostic export" in capsys.readouterr().err


@pytest.mark.parametrize(("status", "body", "auth", "schema", "exit_code"), [
    (200, VALID, "accepted", "valid", 0),
    (401, b"fixture-secret", "rejected", "not_tested", 1),
    (403, b"fixture-secret", "access_denied_or_quota", "not_tested", 1),
    (429, b"fixture-secret", "not_tested", "not_tested", 1),
    (200, b'{"t":["fixture-secret"]}', "accepted", "invalid", 1),
    (200, VALID.replace(b'79.1234567890123456789', b'"fixture-secret"'), "accepted", "invalid", 1),
])
def test_diagnostic_response(isolate, monkeypatch, capsys, status, body, auth, schema, exit_code):
    calls = []

    def request(self, query, headers):
        calls.append(query)
        arguments = parse_qs(query)
        assert arguments["symbol"] == ["FPT"]
        assert arguments["type"] == ["STOCK"]
        assert arguments["resolution"] == ["1D"]
        assert int(arguments["from"][0]) < int(arguments["to"][0])
        assert {"X-API-Key", "X-Aux-Date", "X-Signature"} <= headers.keys()
        return status, "1", body

    monkeypatch.setattr(DnseClient, "_request", request)
    assert dnse_cli.main(ARGS) == exit_code
    assert len(calls) == 1
    stdout, stderr = capsys.readouterr()
    assert "fixture-" not in stdout + stderr
    assert "X-Signature" not in stdout + stderr
    result = json.loads(stdout)
    assert result["credentials_configured"] is True
    assert result["http_status"] == status
    assert result["authentication_status"] == auth
    assert result["response_schema"] == schema
    assert result["retrieved_at"]
    if schema == "valid":
        assert result["element_counts"] == dict.fromkeys("tohlcv", 1)
        assert result["nextTime"] == 0
        assert "79.1234567890123456789" in stdout
    else:
        assert "t" not in result


def test_contract_is_not_modified_and_check_config_remains_blocked(isolate, monkeypatch, capsys):
    before = CONTRACT.read_bytes()
    monkeypatch.setattr(DnseClient, "_request", lambda *_: (200, None, VALID))
    assert dnse_cli.main(ARGS) == 0
    assert CONTRACT.read_bytes() == before
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(["check-config", "--contract", str(CONTRACT)])
    assert "Unverified DNSE contract fields" in capsys.readouterr().err


def test_missing_credentials_do_not_send_request(isolate, monkeypatch, capsys):
    def no_credentials(**kwargs):
        raise CredentialConfigurationError("fixture-secret")

    monkeypatch.setattr(dnse_diagnostic, "load_dnse_credentials", no_credentials)
    monkeypatch.setattr(DnseClient, "_request", lambda *_: pytest.fail("Unexpected HTTP"))
    assert dnse_cli.main(ARGS) == 1
    out = capsys.readouterr().out
    assert json.loads(out)["credentials_configured"] is False
    assert "fixture-secret" not in out


def test_save_is_explicit_and_only_saves_allowlisted_data(isolate, monkeypatch, capsys):
    monkeypatch.setattr(DnseClient, "_request", lambda *_: (200, None, VALID))
    root = PROJECT_ROOT / "tests" / f"diagnostic-test-{uuid4().hex}"
    root.mkdir()
    output = root / "diagnostic.json"
    try:
        assert dnse_diagnostic.run_diagnostic(CONTRACT, SESSIONS, 5, 10, output) == 0
        saved = output.read_text(encoding="utf-8")
        assert saved == capsys.readouterr().out
        assert "fixture-secret" not in saved
        assert "debug" not in json.loads(saved)
        with pytest.raises(dnse_diagnostic.DnseError, match="already exists"):
            dnse_diagnostic.run_diagnostic(CONTRACT, SESSIONS, 5, 10, output)
    finally:
        output.unlink(missing_ok=True)
        root.rmdir()


def test_unverified_signing_profile_blocks_before_credentials(monkeypatch):
    monkeypatch.setattr(dnse_diagnostic, "load_dnse_credentials", lambda **_: pytest.fail("Credentials loaded"))
    monkeypatch.setattr(DnseClient, "_request", lambda *_: pytest.fail("Unexpected HTTP"))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main([
            "diagnose", "--live", "--contract", str(PROJECT_ROOT / "config/application.toml"),
            "--sessions", str(SESSIONS),
        ])


TARGET = 1795572000
BOUNDARY_ARGS = [*ARGS, "--boundary-timestamp", str(TARGET)]


def test_exact_boundary_batch_is_limited_to_four_requests(isolate, monkeypatch, capsys):
    calls = []
    before = CONTRACT.read_bytes()

    def request(self, query, headers):
        params = parse_qs(query)
        assert params["symbol"] == ["FPT"]
        assert params["resolution"] == ["1D"]
        calls.append((int(params["from"][0]), int(params["to"][0]), headers["X-Signature"]))
        # Simulate inclusive from and exclusive to, preserving the raw number token.
        included = calls[-1][0] <= TARGET < calls[-1][1]
        body = VALID.replace(b"1795564800", str(TARGET).encode()) if included else (
            b'{"t":[],"o":[],"h":[],"l":[],"c":[],"v":[],"nextTime":0}'
        )
        return 200, None, body

    monkeypatch.setattr(DnseClient, "_request", request)
    assert dnse_cli.main(BOUNDARY_ARGS) == 0
    assert [(start, end) for start, end, _ in calls] == [
        (TARGET - 1, TARGET + 21600), (TARGET, TARGET + 21600),
        (TARGET - 32400, TARGET), (TARGET - 32400, TARGET + 1),
    ]
    assert len({signature for _, _, signature in calls}) == 4
    output = capsys.readouterr().out
    reports = json.loads(output)["boundary_results"]
    assert [report["case"] for report in reports] == ["from=t-1", "from=t", "to=t", "to=t+1"]
    assert [report["target_occurrences"] for report in reports] == [1, 1, 0, 1]
    assert [report["t"] for report in reports] == [[TARGET], [TARGET], [], [TARGET]]
    assert "79.1234567890123456789" in output
    assert "fixture-" not in output and "X-Signature" not in output
    assert CONTRACT.read_bytes() == before


@pytest.mark.parametrize("status", [401, 403, 429])
def test_boundary_batch_stops_on_http_failure(isolate, monkeypatch, capsys, status):
    responses = iter([(200, None, VALID), (status, "1", b"fixture-secret")])
    monkeypatch.setattr(DnseClient, "_request", lambda *_: next(responses))
    assert dnse_cli.main(BOUNDARY_ARGS) == 1
    out = capsys.readouterr().out
    assert "fixture-secret" not in out
    assert [row["http_status"] for row in json.loads(out)["boundary_results"]] == [200, status]


def test_boundary_requires_a_trading_session(isolate, monkeypatch, capsys):
    monkeypatch.setattr(DnseClient, "_request", lambda *_: pytest.fail("Unexpected HTTP"))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main([*ARGS, "--boundary-timestamp", str(TARGET - 86400)])
    assert "closed reference session" in capsys.readouterr().err
