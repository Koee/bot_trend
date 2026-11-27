"""Bounded, read-only DNSE reference data diagnostics."""

import json
from http.client import HTTPException
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode

from .dnse_auth import sign_read_request
from .dnse_client import MAX_RESPONSE_BYTES, DnseError

MARKETS = {"STO": "HOSE", "STX": "HNX", "UPX": "UPCOM"}
PATHS = {
    "instruments": "/market/instruments", "working-dates": "/market/working-dates",
    "session": "/market/trading-session", "close": "/price/{symbol}/close",
    "actions": "/market/corporate-actions",
}


def request_for(kind, expected, symbol, exchange, page):
    if kind == "instruments":
        symbols = sorted(expected)
        if not 1 <= len(symbols) <= 100 or any(not re.fullmatch(r"[A-Z][A-Z0-9]{2}", s) for s in symbols):
            raise DnseError("Invalid instrument Watchlist scope")
        params = {"symbol": ",".join(symbols), "securityGroupId": "ST", "limit": 100, "page": 1}
    elif kind == "session":
        market = next(key for key, venue in MARKETS.items() if venue == exchange)
        params = {"tscProdGrpId": market, "boardId": "G1"}
    elif kind == "close":
        if not re.fullmatch(r"[A-Z][A-Z0-9]{2}", symbol) or expected.get(symbol) != exchange:
            raise DnseError("Closed Price requires a matching enabled Watchlist symbol and exchange")
        params = {"boardId": "G1"}
    elif kind == "actions":
        params = {"pageIndex": page, "pageSize": 100}
    else:
        params = {}
    return PATHS[kind].format(symbol=symbol), urlencode(params)


def request_json(client, path, query):
    headers = sign_read_request(
        client.credentials, path, query=query, date_header=client.date_header,
        sign_query=client.sign_query, version=client.version, signed_date_field=client.signed_date_field,
    )
    try:
        status, _, body = client._get(path, query, headers)
    except (OSError, ValueError, HTTPException):
        raise DnseError("DNSE reference transport failed") from None
    if status != 200:
        raise DnseError(f"DNSE reference HTTP {status}; request stopped")
    if len(body) > MAX_RESPONSE_BYTES:
        raise DnseError("DNSE reference response too large")
    try:
        return json.loads(body, parse_float=Decimal)
    except (ValueError, RecursionError):
        raise DnseError("Invalid DNSE reference JSON") from None


def _text(row, key):
    value = row[key]
    if not isinstance(value, str):
        raise ValueError
    return value


def _count(row, key):
    value = row[key]
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _vietnam_timestamp(row):
    stamp = _text(row, "time")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}", stamp):
        raise ValueError
    datetime.fromisoformat(stamp)
    return stamp


def inspect(kind, payload, expected, symbol, exchange, page):
    try:
        key = {"instruments": "data", "session": "tradingSessions", "close": "prices",
               "actions": "corporateActions"}[kind]
        raw = payload[key]
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            raise ValueError
        rows = []
        if kind == "instruments":
            total, current, size = (_count(payload, k) for k in ("total", "page", "pageSize"))
            if current != 1 or not 0 < size or total != len(raw) or len(raw) > size:
                raise DnseError("DNSE instrument page incomplete or inconsistent")
            observed = {}
            for item in raw:
                ticker = _text(item, "symbol")
                if ticker not in expected or ticker in observed:
                    raise DnseError("Unexpected or duplicate DNSE instrument")
                actual = MARKETS.get(_text(item, "marketId"))
                metadata = {key: _text(item, key) for key in ("name", "shortName", "listedDate") if key in item}
                if metadata.get("listedDate") and date.fromisoformat(metadata["listedDate"]).isoformat() != metadata["listedDate"]:
                    raise ValueError
                observed[ticker] = (actual, _text(item, "securityGroupId"), metadata)
            for ticker, venue in sorted(expected.items()):
                actual, group, metadata = observed.get(ticker, (None, None, {}))
                rows.append({"symbol": ticker, "expected_exchange": venue, "observed_exchange": actual,
                             **metadata,
                             "security_group": group, "status": "MATCH" if (actual, group) == (venue, "ST")
                             else "MISSING" if ticker not in observed else "MISMATCH"})
        elif kind == "session":
            for item in raw:
                market, board, group = (_text(item, k) for k in ("marketId", "boardId", "tscProdGrpId"))
                if MARKETS.get(market) != exchange or market != group or board != "G1":
                    raise DnseError("Unexpected DNSE trading-session scope")
                rows.append({k: _text(item, k) for k in
                             ("marketId", "boardId", "tscProdGrpId", "tradingSessionId", "eventId")}
                            | {"time": _vietnam_timestamp(item)})
        elif kind == "close":
            for item in raw:
                if (_text(item, "symbol") != symbol or MARKETS.get(_text(item, "marketId")) != exchange
                        or _text(item, "boardId") != "G1"):
                    raise DnseError("Unexpected DNSE Closed Price scope")
                stamp = _vietnam_timestamp(item)
                price = item["closePrice"]
                if type(price) not in (Decimal, int) or not Decimal(price).is_finite() or not 0 <= price:
                    raise ValueError
                rows.append({"symbol": symbol, "exchange": exchange, "boardId": "G1",
                             "close_raw": str(price), "time_vietnam": stamp, "unit": "UNVERIFIED"})
        else:
            pagination = payload["pagination"]
            current, size, total = (_count(pagination, k) for k in ("pageIndex", "pageSize", "totalRecords"))
            if current != page or not 0 < size <= 100 or len(raw) != min(size, max(0, total - page * size)):
                raise DnseError("DNSE corporate-actions page inconsistent")
            for item in raw:
                ticker = _text(item, "symbol")
                ex, record, process = (_text(item, k) for k in ("exDate", "recordDate", "processDate"))
                for value in (ex, record, *([process] if process else [])):
                    if date.fromisoformat(value).isoformat() != value:
                        raise ValueError
                if ticker in expected:
                    rows.append({"symbol": ticker, "exDate": ex, "recordDate": record, "processDate": process,
                                 "name": _text(item, "name")})
            return {"rows": rows, "scope": "upcoming_or_ongoing", "page": page,
                    "total_records": total, "has_next_page": (page + 1) * size < total}
        return {"rows": rows}
    except (KeyError, TypeError, ValueError):
        raise DnseError("Invalid DNSE reference response schema") from None


def execute(client, kind, path, query, expected, symbol, exchange, page):
    payload = request_json(client, path, query)
    return {"source": "DNSE", "endpoint": kind, "retrieved_at": datetime.now(timezone.utc).isoformat(),
            **inspect(kind, payload, expected, symbol, exchange, page)}
