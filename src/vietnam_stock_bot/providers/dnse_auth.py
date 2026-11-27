"""HTTP Signature primitives for DNSE read-only requests."""

import base64
import hmac
import re
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import quote
from uuid import uuid4

from ..credentials import DnseCredentials

OHLC_PATH = "/price/ohlc"


def sign_ohlc(
    credentials: DnseCredentials,
    **options,
) -> dict[str, str]:
    return sign_read_request(credentials, OHLC_PATH, **options)


def sign_read_request(
    credentials: DnseCredentials,
    path: str,
    *,
    query: str,
    date_header: str,
    sign_query: bool,
    signed_date_field: str | None = None,
    version: str | None = None,
    now: datetime | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    if path not in {OHLC_PATH, "/market/instruments", "/market/working-dates",
                    "/market/trading-session", "/market/corporate-actions"} and not re.fullmatch(
                        r"/price/[A-Z][A-Z0-9]{2}/close", path):
        raise ValueError("Unsupported DNSE read-only path")
    if date_header not in {"Date", "X-Aux-Date"}:
        raise ValueError("Unsupported DNSE date header")
    if not re.fullmatch(r"[!-~]+", credentials.api_key) or any(
        char in credentials.api_key for char in '"\\'
    ):
        raise ValueError("Invalid DNSE API key format")
    if version is not None and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version):
        raise ValueError("Invalid DNSE API version")

    instant = now if now is not None else datetime.now(timezone.utc)
    nonce = nonce if nonce is not None else uuid4().hex
    if instant.utcoffset() is None or not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise ValueError("Invalid DNSE signature timestamp or nonce")
    stamp = format_datetime(instant.astimezone(timezone.utc))
    target = f"{path}?{query}" if sign_query and query else path
    date_field = signed_date_field if signed_date_field is not None else date_header.lower()
    if date_field not in {"date", "x-aux-date"}:
        raise ValueError("Unsupported DNSE signed date field")
    message = f"(request-target): get {target}\n{date_field}: {stamp}\nnonce: {nonce}"
    digest = hmac.digest(credentials.api_secret.encode("utf-8"), message.encode("utf-8"), "sha256")
    signature = quote(base64.b64encode(digest).decode("ascii"), safe="")
    headers = {
        "X-API-Key": credentials.api_key,
        date_header: stamp,
        "X-Signature": (
            f'Signature keyId="{credentials.api_key}",algorithm="hmac-sha256",'
            f'headers="(request-target) {date_field}",signature="{signature}",nonce="{nonce}"'
        ),
    }
    if version is not None:
        headers["version"] = version
    return headers
