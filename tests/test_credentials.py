import sys
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from vietnam_stock_bot import __main__, credentials


@pytest.fixture(autouse=True)
def clear_selector(monkeypatch):
    monkeypatch.delenv(credentials.SOURCE_VARIABLE, raising=False)


def test_env_credentials_and_safe_repr(monkeypatch):
    monkeypatch.setenv(credentials.KEY_VARIABLE, "process-value-must-not-win")
    with patch.object(Path, "open", side_effect=lambda **_: StringIO(
        'DNSE_API_KEY="fixture-key" # comment\n'
        "DNSE_API_SECRET='fixture-secret#value'\n"
        "TRADING_ENABLED=true\n"
    )):
        result = credentials.load_dnse_credentials(Path("fixture.env"))
    assert (result.source, result.api_key, result.api_secret) == (
        "env", "fixture-key", "fixture-secret#value",
    )
    assert "fixture" not in repr(result)


@pytest.mark.parametrize("configured,missing", [
    ("DNSE_API_KEY=fixture-key\n", "DNSE_API_SECRET"),
    ("DNSE_API_SECRET=fixture-secret\n", "DNSE_API_KEY"),
])
def test_missing_env_credential(configured, missing):
    with patch.object(Path, "open", side_effect=lambda **_: StringIO(configured)):
        with pytest.raises(credentials.CredentialConfigurationError, match=missing):
            credentials.load_dnse_credentials(Path("fixture.env"))


def test_keyring_reads_existing_setup_format(monkeypatch):
    from keyring.backends.Windows import WinVaultKeyring

    monkeypatch.setenv(credentials.SOURCE_VARIABLE, "keyring")
    with patch.object(Path, "open", side_effect=AssertionError("Unexpected .env access")):
        with patch.object(WinVaultKeyring, "get_password", return_value=(
            '{"api_key":"fixture-key","secret_key":"fixture-secret"}'
        )) as reader:
            result = credentials.load_dnse_credentials()
    reader.assert_called_once_with(credentials.SERVICE, credentials.ACCOUNT)
    assert (result.source, result.api_key, result.api_secret) == (
        "keyring", "fixture-key", "fixture-secret",
    )


def test_invalid_source_does_not_echo_value_or_load_credentials(monkeypatch):
    monkeypatch.setenv(credentials.SOURCE_VARIABLE, "unexpected-fixture-secret")
    with patch.object(Path, "open", side_effect=AssertionError("Unexpected .env access")):
        with pytest.raises(credentials.CredentialConfigurationError) as error:
            credentials.load_dnse_credentials()
    assert "must be env or keyring" in str(error.value)
    assert "unexpected-fixture-secret" not in str(error.value)


def test_keyring_failure_has_no_fallback_or_sensitive_message(monkeypatch):
    from keyring.backends.Windows import WinVaultKeyring

    monkeypatch.setenv(credentials.SOURCE_VARIABLE, "keyring")
    with patch.object(Path, "open", side_effect=AssertionError("Unexpected fallback")):
        with patch.object(WinVaultKeyring, "get_password", side_effect=RuntimeError("fixture-secret")):
            with pytest.raises(credentials.CredentialConfigurationError) as error:
                credentials.load_dnse_credentials()
    assert "fixture-secret" not in str(error.value)
    assert error.value.__suppress_context__


def test_status_prints_only_provider_status(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["bot", "--credentials-status"])
    monkeypatch.setattr(__main__, "load_dnse_credentials", lambda: credentials.DnseCredentials(
        "env", "fixture-key", "fixture-secret",
    ))
    assert __main__.main() == 0
    assert capsys.readouterr().out == "DNSE credentials: configured (source: env)\n"
