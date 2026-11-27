"""Read-only, single-request diagnostic for raw FPT daily market data."""

import json
import re
import tomllib
from datetime import date, datetime, time, timezone
from pathlib import Path

from .credentials import CredentialConfigurationError, load_dnse_credentials
from .history import MARKET_TZ
from .providers.dnse_client import MAX_RESPONSE_BYTES, DnseClient, DnseError
from .providers.dnse_data import load_sessions

SIGNING_PROFILE = {
    "version": "2026-07-23",
    "date_header": "X-Aux-Date",
    "signed_date_field": "x-aux-date",
    "request_target": "path",
}
UNVERIFIED = (
    "price_unit", "volume_unit", "price_basis", "timestamp_anchor",
    "from_boundary", "to_boundary", "positive_nextTime_pagination",
)
ARRAYS = "tohlcv"


class JsonNumber(str):
    """A number token captured by the JSON decoder, kept without rounding."""


class JsonInteger(JsonNumber):
    pass


def _market_data(body: bytes) -> dict:
    if len(body) > MAX_RESPONSE_BYTES:
        raise DnseError("DNSE diagnostic response exceeded size limit")
    try:
        payload = json.loads(body, parse_int=JsonInteger, parse_float=JsonNumber)
        arrays = {key: payload[key] for key in ARRAYS}
        cursor = payload["nextTime"]
    except (ValueError, KeyError, TypeError, RecursionError):
        raise DnseError("Invalid DNSE diagnostic response schema") from None

    for key, values in arrays.items():
        scalar = JsonInteger if key in {"t", "v"} else JsonNumber
        if not isinstance(values, list) or any(not isinstance(value, scalar) for value in values):
            raise DnseError("Invalid DNSE diagnostic response schema")
    if len({len(values) for values in arrays.values()}) != 1 or not isinstance(cursor, JsonInteger):
        raise DnseError("Invalid DNSE diagnostic response schema")
    return arrays | {"nextTime": cursor}


def _json_report(report: dict, market: dict) -> str:
    # Only decoder-validated JSON number tokens are included verbatim.
    fields = {key: json.dumps(value) for key, value in report.items()}
    for key, value in market.items():
        fields[key] = "[" + ", ".join(value) + "]" if isinstance(value, list) else value
    return "{\n" + ",\n".join(
        f"  {json.dumps(key)}: {value}" for key, value in fields.items()
    ) + "\n}"


def _observe(client: DnseClient | None, start: int, end: int, symbol: str) -> tuple[dict, dict]:
    report = {
        "credentials_configured": client is not None,
        "http_status": None,
        "authentication_status": "not_tested",
        "response_schema": "not_tested",
        "element_counts": None,
        "retrieved_at": None,
        "unverified": UNVERIFIED,
    }
    if client is None:
        return report, {}
    try:
        status, body = client.diagnose(start, end, symbol=symbol)
    except DnseError:
        return report, {}

    report["http_status"] = status
    report["retrieved_at"] = datetime.now(timezone.utc).isoformat()
    if status == 401:
        report["authentication_status"] = "rejected"
    elif status == 403:
        report["authentication_status"] = "access_denied_or_quota"
    elif status == 200:
        report["authentication_status"] = "accepted"
        try:
            market = _market_data(body)
        except DnseError:
            report["response_schema"] = "invalid"
        else:
            report["response_schema"] = "valid"
            report["element_counts"] = {key: len(market[key]) for key in ARRAYS}
            return report, market
    return report, {}


def _boundary_windows(sessions, target: int, now: datetime) -> tuple:
    try:
        day = datetime.fromtimestamp(target, MARKET_TZ).date()
    except (ValueError, OverflowError, OSError):
        raise DnseError("Invalid DNSE boundary timestamp") from None
    if day not in sessions or sessions[day][1] > now:
        raise DnseError("DNSE boundary target must belong to a closed reference session")
    start = int(datetime.combine(day, time.min, MARKET_TZ).timestamp())
    end = int(sessions[day][1].timestamp())
    if not 0 < start < target - 1 < target + 1 < end:
        raise DnseError("DNSE boundary target must be inside the reference window")
    return (
        ("from=t-1", target - 1, end),
        ("from=t", target, end),
        ("to=t", start, target),
        ("to=t+1", start, target + 1),
    )


def run_diagnostic(
    contract_path: Path, sessions_path: Path, session_count: int,
    timeout: float, output_path: Path | None, *, boundary_timestamp: int | None = None, symbol: str = "FPT",
    end_session: date | None = None,
) -> int:
    if not re.fullmatch(r"[A-Z][A-Z0-9]{2}", symbol):
        raise DnseError("Invalid HOSE stock symbol")
    contract = tomllib.loads(contract_path.read_text(encoding="utf-8-sig")).get("dnse", {})
    if any(contract.get(key) != value for key, value in SIGNING_PROFILE.items()):
        raise DnseError("DNSE diagnostic requires the verified OHLC signing profile")
    if output_path is not None and output_path.exists():
        raise DnseError("DNSE diagnostic report already exists")

    sessions = load_sessions(sessions_path)
    now = datetime.now(timezone.utc)
    if end_session is not None and (boundary_timestamp is not None or end_session not in sessions
                                    or sessions[end_session][1] > now):
        raise DnseError("Diagnostic end-session must be a closed HOSE session in sample mode")
    if boundary_timestamp is None:
        if end_session is None and not min(sessions) <= now.astimezone(MARKET_TZ).date() <= max(sessions):
            raise DnseError("CALENDAR_OUT_OF_RANGE")
        closed = sorted(day for day, (_, closing) in sessions.items()
                        if closing <= now and (end_session is None or day <= end_session))
        if len(closed) < session_count:
            raise DnseError("DNSE diagnostic requires enough closed reference sessions")
        first = closed[-session_count]
        start = int(datetime.combine(first, time.min, MARKET_TZ).timestamp())
        end = int(sessions[closed[-1]][1].timestamp())
        windows = ((None, start, end),)
    else:
        windows = _boundary_windows(sessions, boundary_timestamp, now)

    client = None
    try:
        credentials = load_dnse_credentials(source="env")
    except CredentialConfigurationError:
        pass
    else:
        client = DnseClient(
            credentials, date_header=SIGNING_PROFILE["date_header"], sign_query=False,
            version=SIGNING_PROFILE["version"], timeout=timeout, retries=0,
            signed_date_field=SIGNING_PROFILE["signed_date_field"],
        )

    results = []
    for case, start, end in windows:
        report, market = _observe(client, start, end, symbol)
        report.update(symbol=symbol, exchange="HOSE", timeframe="D1", **{"from": start, "to": end})
        if case is not None:
            report.update({
                "case": case, "from": start, "to": end,
                "target_timestamp": boundary_timestamp,
                "target_occurrences": sum(
                    int(value) == boundary_timestamp
                    for value in market["t"]
                    if len(value) <= 20
                ) if market else None,
            })
        results.append(_json_report(report, market))
        if not market:
            break

    if boundary_timestamp is None:
        result = results[0]
    else:
        result = '{"boundary_results": [\n' + ",\n".join(results) + "\n]}"
    if output_path is not None and market:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("x", encoding="utf-8") as stream:
            stream.write(result + "\n")
    print(result)
    return 0 if market else 1
