"""Load DNSE credentials from one explicitly selected local source."""

import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .settings import PROJECT_ROOT

SERVICE = "VietnamStockAIBot/DNSE"
ACCOUNT = "OpenAPI"
GEMINI_SERVICE = "VietnamStockAIBot/Gemini"
GEMINI_ACCOUNT = "DeveloperAPI"
# Google also issues authorization keys with a literal "AQ." prefix.
GEMINI_KEY_PATTERN = re.compile(r"(?:[A-Za-z0-9_-]{1,256}|AQ\.[A-Za-z0-9_-]{1,253})", re.ASCII)
GEMINI_ENV_PATH = PROJECT_ROOT / ".env"
GEMINI_SOURCE_VARIABLE = "GEMINI_CREDENTIALS_SOURCE"
GEMINI_KEY_VARIABLE = "GEMINI_API_KEY"


class CredentialStorageError(RuntimeError):
    pass


def _write_to_windows(service: str, account: str, value: str) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Windows Credential Manager is required")
    from win32ctypes.pywin32 import win32cred

    # CredWrite avoids the read-before-write behavior of keyring's Windows backend.
    win32cred.CredWrite({
        "Type": win32cred.CRED_TYPE_GENERIC,
        "TargetName": service,
        "UserName": account,
        "CredentialBlob": value,
        "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
    }, 0)


def save_dnse_credentials(
    api_key: str,
    secret_key: str,
    *,
    writer: Callable[[str, str, str], None] = _write_to_windows,
) -> None:
    if any(not value or value.strip() != value for value in (api_key, secret_key)):
        raise ValueError("Both keys are required and must have no surrounding whitespace")
    payload = json.dumps({"api_key": api_key, "secret_key": secret_key})
    try:
        writer(SERVICE, ACCOUNT, payload)
    except Exception:
        raise CredentialStorageError("Windows Credential Manager write failed") from None


def save_gemini_key(value: str) -> None:
    if not GEMINI_KEY_PATTERN.fullmatch(value):
        raise ValueError("GEMINI_API_KEY_INVALID")
    try:
        _write_to_windows(GEMINI_SERVICE, GEMINI_ACCOUNT, value)
    except Exception:
        raise ValueError("GEMINI_KEYRING_WRITE_FAILED") from None


def _gemini_dotenv(name: str) -> str | None:
    try:
        return read_env(GEMINI_ENV_PATH, {name}).get(name)
    except CredentialConfigurationError:
        raise ValueError("GEMINI_DOTENV_INVALID") from None


def gemini_credentials_source() -> str:
    # Runtime TOML supplies defaults in the process before the resolver runs.
    source = os.getenv(GEMINI_SOURCE_VARIABLE)
    if not source or not source.strip():
        source = _gemini_dotenv(GEMINI_SOURCE_VARIABLE)
    return source.strip() if source and source.strip() else "env"


def load_gemini_key(*, source: str | None = None) -> str:
    source = gemini_credentials_source() if source is None else source
    if source == "env":
        value = os.getenv(GEMINI_KEY_VARIABLE)
        if value and value.strip():
            return value
        return _gemini_dotenv(GEMINI_KEY_VARIABLE) or ""
    if source != "keyring":
        raise ValueError("GEMINI_CREDENTIALS_SOURCE_INVALID")
    try:
        from keyring.backends.Windows import WinVaultKeyring

        return WinVaultKeyring().get_password(GEMINI_SERVICE, GEMINI_ACCOUNT) or ""
    except Exception:
        raise ValueError("GEMINI_KEYRING_READ_FAILED") from None


SOURCE_VARIABLE = "DNSE_CREDENTIALS_SOURCE"
KEY_VARIABLE = "DNSE_API_KEY"
SECRET_VARIABLE = "DNSE_API_SECRET"
ENV_VALUE = re.compile(r"""(?:"([^"]*)"|'([^']*)'|([^\s'"]*))\s*(?:#.*)?""")


@dataclass(frozen=True)
class DnseCredentials:
    source: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


class CredentialConfigurationError(RuntimeError):
    pass


def read_env(path: Path, names: set[str]) -> dict[str, str]:
    values = {}
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                name, _, raw = line.partition("=")
                name = name.strip().removeprefix("export ").strip()
                if name not in names:
                    continue
                match = ENV_VALUE.fullmatch(raw.strip())
                if not match or name in values:
                    raise CredentialConfigurationError("Invalid or duplicate setting in .env")
                values[name] = next(value for value in match.groups() if value is not None)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise CredentialConfigurationError("Cannot read settings from .env") from None
    return values


def load_dnse_credentials(
    env_path: Path = PROJECT_ROOT / ".env", *, source: str | None = None,
) -> DnseCredentials:
    if source is None:
        source = os.environ.get(SOURCE_VARIABLE)
    if source is None:
        values = read_env(env_path, {SOURCE_VARIABLE})
        source = values.get(SOURCE_VARIABLE, "env")

    if source == "env":
        values = read_env(env_path, {KEY_VARIABLE, SECRET_VARIABLE})
        api_key, api_secret = values.get(KEY_VARIABLE), values.get(SECRET_VARIABLE)
    elif source == "keyring":
        if sys.platform != "win32":
            raise CredentialConfigurationError("Windows Credential Manager is unavailable")
        try:
            from keyring.backends.Windows import WinVaultKeyring

            payload = WinVaultKeyring().get_password(SERVICE, ACCOUNT)
            values = json.loads(payload) if payload is not None else {}
            api_key, api_secret = values.get("api_key"), values.get("secret_key")
        except Exception:
            raise CredentialConfigurationError("Cannot read DNSE credentials from Windows Credential Manager") from None
    else:
        raise CredentialConfigurationError("DNSE_CREDENTIALS_SOURCE must be env or keyring")

    for name, value in ((KEY_VARIABLE, api_key), (SECRET_VARIABLE, api_secret)):
        if not isinstance(value, str) or not value.strip():
            raise CredentialConfigurationError(f"Missing {name} in selected credentials source")
        if value != value.strip() or not value.isprintable():
            raise CredentialConfigurationError(f"Invalid {name} in selected credentials source")

    return DnseCredentials(source, api_key, api_secret)
