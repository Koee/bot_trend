"""Local non-secret configuration shared by the Windows launcher and CLI."""

import os
import tomllib

from .settings import PROJECT_ROOT

RUNTIME_PATH = PROJECT_ROOT / "config/runtime.toml"
COMPONENTS = {"dashboard": True, "telegram-assistant": False, "market-monitor": False, "news-collector": False}
MENU_TTLS = {
    "TELEGRAM_MENU_TTL_MINUTES": 60,
    "TELEGRAM_QUESTION_TTL_MINUTES": 30,
    "TELEGRAM_CONFIRMATION_TTL_MINUTES": 5,
}
ENV_OPTIONS = {
    "AI_PROVIDER", "AI_ENABLED", "AI_FREE_ONLY", "AI_ALLOW_PAID", "AI_WEB_SEARCH_ENABLED",
    "GEMINI_CREDENTIALS_SOURCE", "GEMINI_MODEL", "GEMINI_FREE_TIER_CONFIRMED",
    "GEMINI_DAILY_REQUEST_LIMIT", "AI_TIMEOUT_SECONDS", "AI_MAX_OUTPUT_TOKENS",
    "TELEGRAM_ASSISTANT_USER_ID", "TELEGRAM_AI_ENABLED",
    *MENU_TTLS,
}


def load_runtime(path=None):
    path = RUNTIME_PATH if path is None else path
    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError):
        raise ValueError("RUNTIME_CONFIG_INVALID") from None
    if set(config) - {"components", "environment"}:
        raise ValueError("RUNTIME_CONFIG_INVALID")
    components = config.get("components", {})
    options = config.get("environment", {})
    if (not isinstance(components, dict) or components.keys() - COMPONENTS.keys()
            or any(type(value) is not bool for value in components.values())
            or not isinstance(options, dict) or options.keys() - ENV_OPTIONS
            or any(type(value) not in (str, int, bool) for value in options.values())):
        raise ValueError("RUNTIME_CONFIG_INVALID")
    if any(type(options.get(key, limit)) is not int or not 1 <= options.get(key, limit) <= limit
           for key, limit in MENU_TTLS.items()):
        raise ValueError("RUNTIME_CONFIG_INVALID")
    for key, value in options.items():
        default = str(value).lower() if type(value) is bool else str(value)
        if key == "GEMINI_CREDENTIALS_SOURCE" and not os.getenv(key, "").strip():
            os.environ[key] = default
        else:
            os.environ.setdefault(key, default)
    if options.get("AI_FREE_ONLY") is True:
        os.environ["AI_FREE_ONLY"] = "true"
        os.environ["AI_ALLOW_PAID"] = "false"
    return COMPONENTS | components
