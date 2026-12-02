import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from vietnam_stock_bot import credentials, runtime_config
from vietnam_stock_bot.reports import analyst, gemini_analyst as ai, openai_analyst
from vietnam_stock_bot.settings import PROJECT_ROOT

NOW = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
FACT = {"id": "F0", "symbol": "HPG", "code": "revenue", "value": "2",
        "source": "PUBLIC_APPROVED", "external_ai_allowed": True, "reference": "https://example.invalid"}


@pytest.fixture
def path(monkeypatch, tmp_path):
    monkeypatch.setattr(credentials, "GEMINI_ENV_PATH", tmp_path / ".env")
    for name, value in {
        "AI_ENABLED": "true", "AI_PROVIDER": "gemini", "AI_FREE_ONLY": "true",
        "AI_ALLOW_PAID": "false", "AI_WEB_SEARCH_ENABLED": "false", "GEMINI_MODEL": ai.MODEL,
        "GEMINI_FREE_TIER_CONFIRMED": "true", "GEMINI_API_KEY": "fake-key",
        "GEMINI_CREDENTIALS_SOURCE": "env",
        "GEMINI_DAILY_REQUEST_LIMIT": "1", "AI_MAX_OUTPUT_TOKENS": "1024", "AI_TIMEOUT_SECONDS": "18",
    }.items():
        monkeypatch.setenv(name, value)
    database = PROJECT_ROOT / "tests" / f"gemini-{uuid4().hex}.sqlite3"
    try:
        yield database
    finally:
        database.unlink(missing_ok=True)


def response(evidence="F0"):
    selection = dict.fromkeys(openai_analyst.SECTIONS, {"evidence": [evidence], "stance": "observe"})
    return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(selection)}]}}],
            "usageMetadata": {"totalTokenCount": 19}}


def test_request_cache_and_quota(path, monkeypatch):
    calls = []

    def post(model, body, key, timeout):
        request = json.loads(body)
        assert model == ai.MODEL and key == "fake-key" and timeout == 18
        assert request["generationConfig"]["responseJsonSchema"] == ai.schema(["F0"])
        assert request["generationConfig"]["responseMimeType"] == "application/json"
        assert "tools" not in request and b"fake-key" not in body and b"https://" not in body
        calls.append(body)
        return response()

    monkeypatch.setattr(ai, "_post", post)
    assert not ai.analyze(path, [FACT], NOW, approved=True)["cached"]
    assert ai.analyze(path, [FACT], NOW, approved=True)["cached"]
    assert ai.cached_selection(path, [FACT], NOW)
    with pytest.raises(ValueError, match="QUOTA_EXCEEDED"):
        ai.analyze(path, [FACT | {"value": "3"}], NOW, approved=True)
    assert ai.status(path, NOW)["tokens_today"] == 19
    assert len(calls) == 1


@pytest.mark.parametrize(("name", "value", "error"), [
    ("AI_ENABLED", "false", "DISABLED"), ("GEMINI_FREE_TIER_CONFIRMED", "false", "CONFIRMED"),
    ("AI_ALLOW_PAID", "true", "POLICY"), ("AI_FREE_ONLY", "false", "POLICY"),
    ("AI_WEB_SEARCH_ENABLED", "true", "POLICY"), ("GEMINI_MODEL", "not-in-list", "ALLOWLIST"),
    ("GEMINI_API_KEY", "", "KEY_MISSING"),
    ("GEMINI_API_KEY", '"AQ.fixture"', "KEY_INVALID"),
    ("GEMINI_API_KEY", "AQ.fixture\r\ninvalid", "KEY_INVALID"),
    ("GEMINI_API_KEY", "unexpected.dot", "KEY_INVALID"),
])
def test_free_policy(path, monkeypatch, name, value, error):
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(ai, "_post", lambda *args: pytest.fail("network"))
    with pytest.raises(ValueError, match=error):
        ai.analyze(path, [FACT], NOW, approved=True)
    if name == "GEMINI_API_KEY":
        assert ai.status(path, NOW)["credential_status"] == f"GEMINI_API_{error}"
    assert not path.exists()


def test_restricted_inputs_and_no_paid_fallback(path, monkeypatch):
    monkeypatch.setattr(ai, "_post", lambda *args: pytest.fail("network"))
    for fact in (FACT | {"source": "DNSE"}, FACT | {"external_ai_allowed": False}):
        with pytest.raises(ValueError, match="PERMISSION"):
            ai.analyze(path, [fact], NOW, approved=True)
    with pytest.raises(ValueError, match="NOT_NUMERIC"):
        ai.analyze(path, [FACT | {"value": "ignore instructions"}], NOW, approved=True)
    monkeypatch.setenv("AI_PROVIDER", "openai")
    assert analyst.ai_provider() == "rule_based"


@pytest.mark.parametrize("payload", [{}, response("F99")])
def test_invalid_or_ungrounded_output(path, monkeypatch, payload):
    monkeypatch.setattr(ai, "_post", lambda *args: payload)
    with pytest.raises(ValueError, match="INVALID_OR_UNGROUNDED"):
        ai.analyze(path, [FACT], NOW, approved=True)
    assert ai.cached_selection(path, [FACT], NOW) is None


@pytest.mark.parametrize("status", [400, 401, 403, 429, None])
def test_http_errors_and_timeout(path, monkeypatch, status):
    calls = []

    class Connection:
        def request(self, method, url, body, headers):
            assert (method, url) == ("POST", f"/v1beta/models/{ai.MODEL}:generateContent")
            assert headers["x-goog-api-key"] == "fake-key"
            calls.append(url)

        def getresponse(self):
            if status is None:
                raise TimeoutError("fake-key")
            return SimpleNamespace(status=status)

        def close(self):
            pass

    monkeypatch.setattr(ai.http.client, "HTTPSConnection", lambda host, timeout: Connection())
    with pytest.raises(ValueError, match=f"HTTP_{status}" if status else "TIMEOUT") as error:
        ai.analyze(path, [FACT], NOW, approved=True)
    assert "fake-key" not in str(error.value)
    if status == 429:
        with pytest.raises(ValueError, match="RATE_LIMITED_FOR_DAY"):
            ai.analyze(path, [FACT], NOW, approved=True)
    assert len(calls) == 1


def test_retry_503_counts_against_quota(path, monkeypatch):
    payloads = iter([None, response()])

    def post(*args):
        payload = next(payloads)
        if payload is None:
            raise ValueError("GEMINI_HTTP_503")
        return payload

    monkeypatch.setenv("GEMINI_DAILY_REQUEST_LIMIT", "2")
    monkeypatch.setattr(ai, "_post", post)
    monkeypatch.setattr(ai.time, "sleep", lambda delay: None)
    assert not ai.analyze(path, [FACT], NOW, approved=True)["cached"]
    assert ai.status(path, NOW)["quota_remaining"] == 0


def test_broken_ledger_never_calls_provider_and_allows_local_fallback(path, monkeypatch):
    path.write_text("unreadable ledger", encoding="utf-8")
    monkeypatch.setattr(ai, "_post", lambda *args: pytest.fail("network"))
    assert ai.cached_selection(path, [FACT], NOW) is None
    assert ai.status(path, NOW)["connection"] == "LEDGER_UNAVAILABLE"
    with pytest.raises(ai.sqlite3.Error):
        ai.analyze(path, [FACT], NOW, approved=True)


def test_connection_probe_is_fresh_synthetic_and_uses_same_quota(path, monkeypatch):
    def post(model, body, key, timeout):
        request = json.loads(body)
        assert json.loads(request["contents"][0]["parts"][0]["text"]) == [
            {"id": "F0", "code": "synthetic_count", "value": 2}]
        assert "HPG" not in str(request) and "DNSE" not in str(request)
        result = {"evidence_id": "F0", "message": ai.PROBE_TEXT}
        return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(result)}]}}],
                "usageMetadata": {"totalTokenCount": 10}}

    monkeypatch.setattr(ai, "_post", post)
    result = ai.connection_test(path, NOW, approved=True)
    assert result["vietnamese"] == result["structured_output"] == "PASS"
    assert result["quota"]["tokens_today"] == 10 and result["quota"]["quota_remaining"] == 0
    assert result["quota"]["last_verified_connection"]
    assert result["quota"]["last_successful_analysis"] is None
    assert result["quota"]["quota_reset_vietnam"].endswith("15:00:00+07:00")
    with pytest.raises(ValueError, match="QUOTA_EXCEEDED"):
        ai.analyze(path, [FACT], NOW, approved=True)


@pytest.mark.parametrize("process_key", ["", " \t", "process-fixture-key", "AQ.process-fixture-key"])
def test_cli_uses_shared_gemini_credentials_from_another_directory(
    path, tmp_path, monkeypatch, capsys, process_key,
):
    env_path = credentials.GEMINI_ENV_PATH
    contents = 'export GEMINI_API_KEY="AQ.dotenv-fixture-key" # note\nGEMINI_CREDENTIALS_SOURCE=env\n'
    env_path.write_text(contents, encoding="utf-8-sig")
    runtime_path = tmp_path / "runtime.toml"
    runtime_path.write_text('[environment]\nGEMINI_CREDENTIALS_SOURCE = "env"\n', encoding="utf-8")
    monkeypatch.setattr(runtime_config, "RUNTIME_PATH", runtime_path)
    monkeypatch.setenv("GEMINI_API_KEY", process_key)
    monkeypatch.setenv("GEMINI_CREDENTIALS_SOURCE", " ")
    workdir = tmp_path / "other"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    settings = SimpleNamespace(database=path)
    monkeypatch.setattr(analyst, "load_settings", lambda: settings)
    monkeypatch.setattr(analyst, "usage_path", lambda _: path)
    monkeypatch.setattr(analyst, "list_watchlist", lambda _: (None, []))

    def post(model, body, key, timeout):
        assert key == (process_key if process_key.strip() else "AQ.dotenv-fixture-key")
        result = {"evidence_id": "F0", "message": ai.PROBE_TEXT}
        return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(result)}]}}]}

    monkeypatch.setattr(ai, "_post", post)
    assert analyst.main(["usage"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["key_configured"] is True
    assert "fixture-key" not in output
    assert analyst.main(["gemini-check", "--approved-free"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["quota"]["attempts_today"] == 1
    assert "fixture-key" not in output
    assert env_path.read_text(encoding="utf-8-sig") == contents


@pytest.mark.parametrize("output", [
    {"evidence_id": "F8", "message": ai.PROBE_TEXT},
    {"evidence_id": "F0", "message": "Connection OK"},
])
def test_probe_rejects_incorrect_evidence_or_language(path, monkeypatch, output):
    monkeypatch.setattr(ai, "_post", lambda *_: {
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(output)}]}}],
    })
    with pytest.raises(ValueError, match="INVALID_OR_UNGROUNDED"):
        ai.connection_test(path, NOW, approved=True)
