"""Load and validate project configuration without loading secrets."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TIMEZONE = "Asia/Ho_Chi_Minh"
PROVIDERS = ("dnse", "ssi", "vnstock")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
EXCHANGES = ("HOSE", "HNX", "UPCOM")


@dataclass(frozen=True)
class WatchEntry:
    symbol: str
    exchange: str | None
    group: str
    enabled: bool
    priority: str = "normal"


@dataclass(frozen=True)
class Settings:
    database: Path
    timezone: ZoneInfo
    log_level: str
    watchlist: dict[str, tuple[str, ...]]
    providers: dict[str, bool]
    trading_enabled: bool
    analysis_window_days: int = 7
    history_lookback_sessions: int = 200
    closed_candles_only: bool = True
    auto_update_enabled: bool = True
    watchlist_entries: tuple[WatchEntry, ...] | None = None


def read_watchlist(path: Path) -> dict[str, tuple[str, ...]]:
    """Read the existing grouped YAML watchlist using its documented subset."""
    return _read_watchlist(path)[0]


def _read_watchlist(path: Path):
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    first = next((line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")), "")
    if first.startswith("- "):
        entries = _read_structured_watchlist(lines)
        grouped: dict[str, list[str]] = {}
        for entry in entries:
            grouped.setdefault(entry.group, []).append(entry.symbol)
        return {key: tuple(items) for key, items in grouped.items()}, entries

    groups: dict[str, list[str]] = {}
    current_group = None
    in_watchlist = False
    found_watchlist = False
    for number, raw_line in enumerate(lines, 1):
        line = raw_line.split("#", 1)[0].rstrip()
        if not line:
            continue
        if not line[0].isspace():
            in_watchlist = line == "watchlist:"
            current_group = None
            if re.match(r"^watchlist\s*:", line):
                if not in_watchlist or found_watchlist:
                    raise ValueError(f"Invalid watchlist mapping on line {number}")
                found_watchlist = True
            continue
        if not in_watchlist:
            continue
        group = re.fullmatch(r"  ([a-z][a-z0-9_]*):(?: \[\])?", line)
        if group and group[1] not in groups:
            groups[group[1]] = []
            current_group = None if line.endswith("[]") else group[1]
            continue
        item = re.fullmatch(r"    - ([A-Z0-9]{1,20})", line)
        if item and current_group is not None and item[1] not in groups[current_group]:
            groups[current_group].append(item[1])
            continue
        raise ValueError(f"Invalid or duplicate watchlist entry on line {number}")
    if not found_watchlist:
        raise ValueError("Missing watchlist mapping")
    return {name: tuple(symbols) for name, symbols in groups.items()}, None


def _read_structured_watchlist(lines: list[str]) -> tuple[WatchEntry, ...]:
    expected = {"symbol", "exchange", "enabled", "priority", "group"}
    records: list[dict[str, str]] = []
    for number, raw_line in enumerate(lines, 1):
        line = raw_line.split("#", 1)[0].rstrip()
        if not line:
            continue
        match = re.fullmatch(r"(- |  )([a-z]+): ([A-Za-z0-9_]+)", line)
        if not match:
            raise ValueError(f"Invalid structured watchlist field on line {number}")
        prefix, key, value = match.groups()
        if prefix == "- ":
            records.append({})
        if not records or key not in expected or key in records[-1]:
            raise ValueError(f"Unknown or duplicate watchlist field on line {number}")
        records[-1][key] = value

    entries = []
    seen = set()
    for row in records:
        if set(row) != expected:
            raise ValueError("Each watchlist entry requires symbol, exchange, enabled, priority and group")
        symbol, exchange = row["symbol"].upper(), row["exchange"].upper()
        group = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", row["group"]).lower()
        if (
            not re.fullmatch(r"[A-Z][A-Z0-9]{2}", symbol) or exchange not in EXCHANGES
            or not re.fullmatch(r"[a-z][a-z0-9_]*", group)
            or row["enabled"] not in {"true", "false"} or row["priority"] not in {"high", "normal", "low"}
        ):
            raise ValueError("Invalid symbol, exchange, enabled, priority or group in structured watchlist")
        pair = (symbol, exchange)
        if pair in seen:
            raise ValueError("Duplicate symbol and exchange in structured watchlist")
        seen.add(pair)
        entries.append(WatchEntry(symbol, exchange, group, row["enabled"] == "true", row["priority"]))
    return tuple(entries)


def load_settings(path: Path = PROJECT_ROOT / "config/application.toml") -> Settings:
    with path.open("rb") as config:
        document = tomllib.loads(config.read().decode("utf-8-sig"))
    application = document.get("application")
    providers = document.get("providers")
    if not isinstance(application, dict) or not isinstance(providers, dict):
        raise ValueError("Application and providers tables are required")
    if application.get("TRADING_ENABLED") is not False:
        raise ValueError("TRADING_ENABLED must be false")
    if set(providers) != set(PROVIDERS) or any(value is not False for value in providers.values()):
        raise ValueError("All Phase 1 data providers must be present and disabled")
    if application.get("timezone") != TIMEZONE:
        raise ValueError("Application timezone must be Asia/Ho_Chi_Minh")
    level = application.get("log_level")
    if level not in LOG_LEVELS:
        raise ValueError("Unsupported log level")

    monitoring = document.get("monitoring", {})
    if not isinstance(monitoring, dict):
        raise ValueError("Monitoring settings must be a TOML table")
    days = monitoring.get("analysis_window_days", 7)
    lookback = monitoring.get("history_lookback_sessions", 200)
    if type(days) is not int or days not in (7, 14, 30):
        raise ValueError("analysis_window_days must be 7, 14 or 30")
    if type(lookback) is not int or lookback <= 0:
        raise ValueError("history_lookback_sessions must be a positive integer")
    closed_only = monitoring.get("closed_candles_only", True)
    auto_update = monitoring.get("auto_update_enabled", True)
    if closed_only is not True or type(auto_update) is not bool:
        raise ValueError("D1 monitoring requires closed candles and a boolean auto_update_enabled")

    root = path.resolve().parent
    paths = {}
    for key in ("database", "watchlist"):
        value = application.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing application path: {key}")
        paths[key] = root / value
    watchlist, entries = _read_watchlist(paths["watchlist"])
    return Settings(
        paths["database"], ZoneInfo(TIMEZONE), level, watchlist,
        providers, application["TRADING_ENABLED"],
        days, lookback, closed_only, auto_update, entries,
    )
