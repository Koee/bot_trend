"""Read-only DNSE OHLC transport and response parsing."""

import http.client
import json
import socket
import ssl
import time
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlencode

from ..credentials import DnseCredentials
from .dnse_auth import OHLC_PATH, sign_ohlc

HOST = "openapi.dnse.com.vn"
MAX_RESPONSE_BYTES = 2_000_000


class DnseError(RuntimeError):
    pass


@dataclass(frozen=True)
class OhlcPage:
    rows: tuple[tuple, ...]
    next_time: int | None


def parse_ohlc(body: bytes) -> OhlcPage:
    try:
        payload = json.loads(body, parse_float=Decimal)
        columns = [payload[key] for key in "tohlcv"]
        cursor = payload["nextTime"]
    except (ValueError, TypeError, KeyError):
        raise DnseError("Invalid DNSE OHLC response schema") from None
    if any(not isinstance(column, list) for column in columns):
        raise DnseError("Invalid DNSE OHLC response schema")
    if len({len(column) for column in columns}) != 1:
        raise DnseError("Unequal DNSE OHLC array lengths")
    if type(cursor) is not int or not 0 <= cursor < 2**63:
        raise DnseError("Invalid DNSE nextTime")
    rows = tuple(zip(*columns, strict=True))
    for stamp, *prices, volume in rows:
        if type(stamp) is not int or stamp <= 0 or type(volume) is not int or not 0 <= volume < 2**63:
            raise DnseError("Invalid DNSE OHLC timestamp or volume")
        if any(type(price) not in (Decimal, int) or not Decimal("0.001") <= price < 10**15 for price in prices):
            raise DnseError("Invalid DNSE OHLC price")
        opening, high, low, closing = prices
        if not low <= min(opening, closing) <= max(opening, closing) <= high:
            raise DnseError("Invalid DNSE OHLC price range")
    if len({row[0] for row in rows}) != len(rows):
        raise DnseError("Duplicate DNSE OHLC timestamp")
    return OhlcPage(rows, cursor or None)


class DnseClient:
    def __init__(
        self, credentials: DnseCredentials, *, date_header: str, sign_query: bool,
        version: str | None = None, timeout: float = 10, retries: int = 2,
        pagination: str = "reject", signed_date_field: str | None = None,
    ):
        if not 0 < timeout <= 60 or not 0 <= retries <= 3:
            raise ValueError("Invalid DNSE timeout or retry limit")
        if pagination not in {"reject", "forward_from", "backward_to"}:
            raise ValueError("Invalid DNSE pagination contract")
        self.pagination = pagination
        self.credentials = credentials
        self.date_header = date_header
        self.sign_query = sign_query
        self.signed_date_field = signed_date_field
        self.version = version
        self.timeout = timeout
        self.retries = retries

    def _request(self, query: str, headers: dict[str, str]) -> tuple[int, str | None, bytes]:
        return self._get(OHLC_PATH, query, headers)

    def _get(self, path: str, query: str, headers: dict[str, str]) -> tuple[int, str | None, bytes]:
        connection = http.client.HTTPSConnection(
            HOST, timeout=self.timeout, context=ssl.create_default_context(),
        )
        try:
            connection.request("GET", f"{path}?{query}" if query else path, headers=headers)
            response = connection.getresponse()
            body = response.read(MAX_RESPONSE_BYTES + 1) if response.status == 200 else b""
            return response.status, response.getheader("Retry-After"), body
        finally:
            connection.close()

    def _signed_request(self, symbol: str, start: int, end: int) -> tuple[int, str | None, bytes]:
        query = urlencode({
            "symbol": symbol, "type": "STOCK", "resolution": "1D", "from": start, "to": end,
        })
        headers = sign_ohlc(
            self.credentials, query=query, date_header=self.date_header,
            sign_query=self.sign_query, version=self.version,
            signed_date_field=self.signed_date_field,
        )
        return self._request(query, headers)

    def diagnose(self, start: int, end: int, *, symbol: str = "FPT") -> tuple[int, bytes]:
        """Make one OHLC request without retries or pagination."""
        if not 0 < start < end:
            raise ValueError("Invalid DNSE diagnostic UTC range")
        try:
            status, _, body = self._signed_request(symbol, start, end)
        except (OSError, http.client.HTTPException, ValueError):
            raise DnseError("DNSE diagnostic transport failed") from None
        return status, body

    def _page(self, symbol: str, start: int, end: int) -> OhlcPage:
        for attempt in range(self.retries + 1):
            delay = 2**attempt
            try:
                status, retry_after, body = self._signed_request(symbol, start, end)
            except (ssl.SSLError, http.client.HTTPException, ValueError):
                raise DnseError("DNSE secure transport failed") from None
            except (TimeoutError, socket.gaierror, OSError):
                failure = "DNSE connection failed or timed out"
            else:
                if status == 200:
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise DnseError("DNSE response exceeded size limit")
                    return parse_ohlc(body)
                failure = f"DNSE HTTP {status}"
                if status not in {429, 500, 502, 503, 504}:
                    raise DnseError(failure)
                if retry_after:
                    retry_after = retry_after.strip()
                    if retry_after not in {"0", "1", "2", "3", "4", "5"}:
                        raise DnseError(failure)
                    delay = max(delay, int(retry_after))
            if attempt == self.retries:
                raise DnseError(failure)
            time.sleep(delay)
        raise AssertionError("Invalid retry state")

    def history(self, symbol: str, start: int, end: int) -> tuple[tuple, ...]:
        if not symbol.isascii() or not symbol.isalnum() or not symbol.isupper():
            raise ValueError("Invalid DNSE stock symbol")
        if not 0 < start <= end:
            raise ValueError("Invalid DNSE UTC range")
        low, high = start, end
        rows = {}
        seen_cursors = set()
        for _ in range(16):
            page = self._page(symbol, low, high)
            for row in page.rows:
                stamp = row[0]
                if not low <= stamp <= high:
                    raise DnseError("DNSE OHLC timestamp outside requested range")
                if stamp in rows:
                    raise DnseError("Duplicate DNSE OHLC timestamp across pages")
                rows[stamp] = row
            cursor = page.next_time
            if cursor is None:
                if not rows:
                    raise DnseError("DNSE returned no OHLC candles")
                return tuple(rows[stamp] for stamp in sorted(rows))
            if self.pagination == "reject":
                raise DnseError("DNSE returned nextTime; pagination contract is unverified")
            if cursor in seen_cursors:
                raise DnseError("Repeated DNSE nextTime")
            seen_cursors.add(cursor)
            if self.pagination == "forward_from" and low < cursor <= high:
                low = cursor
            elif self.pagination == "backward_to" and low <= cursor < high:
                high = cursor
            else:
                raise DnseError("DNSE nextTime did not advance within the requested range")
        raise DnseError("DNSE pagination exceeded request limit")
