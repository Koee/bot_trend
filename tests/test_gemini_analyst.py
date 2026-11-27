import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from vietnam_stock_bot.reports import analyst, gemini_analyst as ai, openai_analyst
from vietnam_stock_bot.settings import PROJECT_ROOT

NOW = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
FACT = {"id": "F0", "symbol": "HPG", "code": "revenue", "value": "2",
        "source": "PUBLIC_APPROVED", "external_ai_allowed": True, "reference": "https://example.invalid"}


@pytest.fixture
def path(monkeypatch):
    for name, value in {
        "AI_ENABLED": "true", "AI_PROVIDER": "gemini", "AI_FREE_ONLY": "true",
        "AI_ALLOW_PAID": "false", "AI_WEB_SEARCH_ENABLED": "false", "GEMINI_MODEL": ai.MODEL,
        "GEMINI_FREE_TIER_CONFIRMED": "true", "GEMINI_API_KEY": "fake-key",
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
])
def test_free_policy(path, monkeypatch, name, value, error):
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(ai, "_post", lambda *args: pytest.fail("network"))
    with pytest.raises(ValueError, match=error):
        ai.analyze(path, [FACT], NOW, approved=True)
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


@pytest.mark.parametrize("status", [401, 403, 429, None])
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
