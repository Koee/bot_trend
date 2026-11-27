"""Normalize DNSE rows against a verified data contract and reference sessions."""

import csv
import tomllib
from datetime import date, datetime, time, timezone
from pathlib import Path

from ..history import MARKET_TZ, DailyBar
from .dnse_client import DnseError


def load_contract(path: Path, *, mode: str = "strict") -> dict:
    contract = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("dnse", {})
    required = {
        "date_header": ("Date", "X-Aux-Date"),
        "signed_date_field": ("date", "x-aux-date"),
        "request_target": ("path", "path_and_query"),
        "price_unit": ("VND", "THOUSAND_VND"),
        "volume_unit": ("shares",),
        "price_basis": ("adjusted", "unadjusted"),
        "timestamp_anchor": ("utc_midnight", "local_midnight", "session_open"),
        "from_boundary": ("inclusive", "exclusive"),
        "to_boundary": ("inclusive", "exclusive"),
    }
    if mode == "buffered_window":
        contract = _buffered_contract(contract)
        required.pop("from_boundary")
        required.pop("to_boundary")
    elif mode != "strict":
        raise DnseError("Invalid DNSE import mode")
    unresolved = [key for key, choices in required.items() if contract.get(key) not in choices]
    if unresolved:
        raise DnseError("Unverified DNSE contract fields: " + ", ".join(unresolved))
    if contract.get("pagination", "reject") not in {"reject", "forward_from", "backward_to"}:
        raise DnseError("Invalid DNSE pagination contract")
    if not contract.get("reference") or not isinstance(contract["reference"], str):
        raise DnseError("DNSE contract requires an official reference")
    if contract.get("version") is not None:
        try:
            version = date.fromisoformat(contract["version"])
            if version.isoformat() != contract["version"]:
                raise ValueError
        except (TypeError, ValueError):
            raise DnseError("Invalid DNSE API version") from None
    return contract


def _buffered_contract(contract: dict) -> dict:
    if contract.get("pagination", "reject") != "reject":
        raise DnseError("Buffered DNSE import requires pagination=reject")
    profile = contract.get("buffered_window", {})
    empirical = {
        "price_unit": "THOUSAND_VND",
        "volume_unit": "shares",
        "timestamp_anchor": "session_open",
    }
    if any(profile.get(key) != value for key, value in empirical.items()):
        raise DnseError("Buffered DNSE import requires the FPT D1 empirical profile")
    missing = []
    if profile.get("price_basis") not in {"adjusted", "unadjusted"} or not _provided(
        profile, "price_basis_provider_reference",
    ):
        missing.append("price_basis_provider_reference (confirmed price basis)")
    if not _provided(profile, "storage_provider_reference"):
        missing.append("storage_provider_reference (confirmed storage permission)")
    if missing:
        raise DnseError("Buffered DNSE import blocked: " + ", ".join(missing))
    return contract | empirical | {"price_basis": profile["price_basis"]}


def _provided(profile: dict, key: str) -> bool:
    value = profile.get(key)
    return isinstance(value, str) and bool(value.strip())


def buffered_bounds(sessions) -> tuple[int, int]:
    """Surround the selected session opens while staying inside those local dates."""
    first, last = min(sessions), max(sessions)
    start = int(sessions[first][0].timestamp()) - 1
    end = int(sessions[last][0].timestamp()) + 1
    if (
        datetime.fromtimestamp(start, MARKET_TZ).date() != first
        or datetime.fromtimestamp(end, MARKET_TZ).date() != last
        or end > sessions[last][1].timestamp()
    ):
        raise DnseError("DNSE buffered window exceeds the selected session dates or close")
    return start, end


def import_bounds(sessions, contract, mode):
    if mode == "buffered_window":
        return buffered_bounds(sessions)
    anchors = [session_anchor(day, opening, contract["timestamp_anchor"])
               for day, (opening, _) in sessions.items()]
    start = min(anchors) - int(contract["from_boundary"] == "exclusive")
    end = max(anchors) + int(contract["to_boundary"] == "exclusive")
    return start, max(end, start + 1)


def storage_contract(path, mode, *, scope=None):
    contract = load_contract(path, mode=mode)
    if mode == "strict":
        if any(not _provided(contract, key)
               for key in ("storage_provider_reference", "price_basis_provider_reference")):
            raise DnseError("CONTRACT_BLOCKED: strict import requires storage and price-basis provider references")
        if not _provided(contract, "confirmation_scope") or (scope and contract["confirmation_scope"] != scope):
            raise DnseError("CONTRACT_BLOCKED: strict import requires the exact confirmed symbol/exchange/timeframe")
    elif scope not in (None, "FPT/HOSE/D1"):
        raise DnseError("CONTRACT_BLOCKED: buffered import is restricted to FPT/HOSE/D1")
    return contract


def load_sessions(path: Path) -> dict[date, tuple[datetime, datetime]]:
    sessions = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            day = date.fromisoformat(row["session_date"])
            opening = datetime.fromisoformat(row["opened_at"])
            closing = datetime.fromisoformat(row["closed_at"])
            if (day in sessions or any(
                instant.utcoffset() is None or instant.astimezone(MARKET_TZ).date() != day
                or instant.microsecond
                for instant in (opening, closing)
            ) or opening >= closing):
                raise DnseError("Invalid or duplicate reference session")
            sessions[day] = (opening, closing)
    if not sessions:
        raise DnseError("Reference sessions are empty")
    return sessions


def session_anchor(day: date, opening: datetime, anchor: str) -> int:
    if anchor == "session_open":
        return int(opening.timestamp())
    zone = timezone.utc if anchor == "utc_midnight" else MARKET_TZ
    return int(datetime.combine(day, time.min, zone).timestamp())


def normalize_rows(rows, sessions, contract, now: datetime) -> list[DailyBar]:
    anchors = {
        session_anchor(day, opening, contract["timestamp_anchor"]): day
        for day, (opening, _) in sessions.items()
    }
    multiplier = 1 if contract["price_unit"] == "VND" else 1000
    bars = []
    seen = set()
    start, end = min(sessions), max(sessions)
    for stamp, *prices, volume in rows:
        day = anchors.get(stamp)
        if day is None or day in seen:
            raise DnseError("Unexpected or duplicate DNSE session timestamp")
        opening, closing = sessions[day]
        vnd = []
        for price in prices:
            numerator, denominator = price.as_integer_ratio()
            amount, remainder = divmod(numerator * multiplier, denominator)
            if remainder:
                raise DnseError("DNSE price cannot be converted to integer VND without rounding")
            vnd.append(amount)
        bar = DailyBar(day, opening, closing, *vnd, volume)
        try:
            bar.validate(start, end, now)
        except ValueError as error:
            raise DnseError(str(error)) from None
        bars.append(bar)
        seen.add(day)
    missing = sorted(set(sessions) - seen)
    if missing:
        raise DnseError("Missing DNSE reference sessions: " + ", ".join(map(str, missing)))
    return sorted(bars, key=lambda bar: bar.session_date)
