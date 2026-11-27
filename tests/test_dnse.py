import base64
import hashlib
import hmac
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from urllib.parse import quote
from uuid import uuid4

import pytest

from vietnam_stock_bot import dnse_cli
from vietnam_stock_bot.credentials import CredentialConfigurationError, DnseCredentials
from vietnam_stock_bot.history import MARKET_TZ
from vietnam_stock_bot.providers.dnse_auth import sign_ohlc
from vietnam_stock_bot.providers.dnse_client import DnseClient, DnseError, parse_ohlc
from vietnam_stock_bot.providers.dnse_data import normalize_rows
from vietnam_stock_bot.settings import PROJECT_ROOT
from vietnam_stock_bot.storage.database import read_dnse_daily, save_dnse_daily

CREDENTIALS = DnseCredentials("env", "fixture-key", "fixture-secret")
DAY = date(2024, 1, 2)
STAMP = 1704153600
NOW = datetime(2024, 1, 4, tzinfo=timezone.utc)


@pytest.fixture
def client():
    return DnseClient(CREDENTIALS, date_header="X-Aux-Date", sign_query=False, retries=1)


def sample(**override):
    payload = {"t": [STAMP], "o": [12], "h": [13], "l": [11], "c": [12], "v": [10], "nextTime": 0}
    return json.dumps(payload | override).encode()


def test_signature_against_independent_test_vector():
    nonce = "a" * 32
    target = "/price/ohlc?symbol=FPT"
    canonical = f"(request-target): get {target}\ndate: Thu, 04 Jan 2024 00:00:00 +0000\nnonce: {nonce}"
    expected = quote(base64.b64encode(hmac.new(
        b"fixture-secret", canonical.encode(), hashlib.sha256,
    ).digest()), safe="")
    headers = sign_ohlc(
        CREDENTIALS, query="symbol=FPT", date_header="Date", sign_query=True, now=NOW, nonce=nonce,
        version="2026-07-23",
    )
    assert headers["Date"] == "Thu, 04 Jan 2024 00:00:00 +0000"
    assert headers["version"] == "2026-07-23"
    assert headers["X-Signature"] == (
        'Signature keyId="fixture-key",algorithm="hmac-sha256",'
        f'headers="(request-target) date",signature="{expected}",nonce="{nonce}"'
    )


@pytest.mark.parametrize("status", [301, 401, 403])
def test_nonretryable_status_no_redirect_or_secret(client, monkeypatch, status):
    calls = []
    def request(*args):
        calls.append(args)
        return status, None, b"fixture-secret"
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(DnseError, match=f"HTTP {status}") as error:
        client.history("FPT", STAMP, STAMP)
    assert len(calls) == 1 and "fixture" not in str(error.value)


@pytest.mark.parametrize("failure", ["timeout", "rate-limit"])
def test_bounded_retry_uses_fresh_signature(client, monkeypatch, failure):
    signatures = []
    def request(query, headers):
        assert query == f"symbol=FPT&type=STOCK&resolution=1D&from={STAMP}&to={STAMP}"
        assert "X-Aux-Date" in headers
        signatures.append(headers["X-Signature"])
        if len(signatures) == 1:
            if failure == "timeout":
                raise TimeoutError("fixture-secret")
            return 429, "1", b""
        return 200, None, sample()
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr("vietnam_stock_bot.providers.dnse_client.time.sleep", lambda _: None)
    assert len(client.history("FPT", STAMP, STAMP)) == 1
    assert len(signatures) == 2 and signatures[0] != signatures[1]


@pytest.mark.parametrize("body", [
    b"<html>fixture-secret</html>", sample(c=[]), sample(h=[5]), sample(v=[-1]),
    sample(t=[True]), sample(t=[STAMP, STAMP], o=[12, 12], h=[13, 13], l=[11, 11],
                            c=[12, 12], v=[10, 10]),
])
def test_invalid_schema_or_ohlcv_does_not_echo_response(body):
    with pytest.raises(DnseError) as error:
        parse_ohlc(body)
    assert "fixture-secret" not in str(error.value)


def test_empty_response(client, monkeypatch):
    monkeypatch.setattr(client, "_request", lambda *_: (
        200, None, sample(t=[], o=[], h=[], l=[], c=[], v=[]),
    ))
    with pytest.raises(DnseError, match="no OHLC"):
        client.history("FPT", STAMP, STAMP)


def test_repeated_cursor(monkeypatch):
    client = DnseClient(
        CREDENTIALS, date_header="Date", sign_query=False, pagination="forward_from",
    )
    pages = iter([sample(nextTime=STAMP + 1), sample(
        t=[], o=[], h=[], l=[], c=[], v=[], nextTime=STAMP + 1,
    )])
    monkeypatch.setattr(client, "_request", lambda *_: (200, None, next(pages)))
    with pytest.raises(DnseError, match="Repeated DNSE nextTime"):
        client.history("FPT", STAMP, STAMP + 100)


def test_transport_fixed_to_https_read_only(client, monkeypatch):
    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == "openapi.dnse.com.vn"
            assert timeout == 10 and context.check_hostname
        def request(self, method, path, *, headers):
            assert method == "GET" and path.startswith("/price/ohlc?")
        def getresponse(self):
            return self
        status = 302
        def getheader(self, name):
            return None
        def close(self):
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", Connection)
    with pytest.raises(DnseError, match="HTTP 302"):
        client.history("FPT", STAMP, STAMP)


def sessions_for(day=DAY):
    return {
        day: (
            datetime(day.year, day.month, day.day, 9, tzinfo=MARKET_TZ),
            datetime(day.year, day.month, day.day, 15, tzinfo=MARKET_TZ),
        )
    }


def test_closed_and_missing_sessions():
    rows = parse_ohlc(sample()).rows
    contract = {"timestamp_anchor": "utc_midnight", "price_unit": "THOUSAND_VND"}
    bars = normalize_rows(rows, sessions_for(), contract, NOW)
    assert bars[0].open_vnd == 12000
    with pytest.raises(DnseError, match="closed session"):
        normalize_rows(rows, sessions_for(), contract, datetime.fromtimestamp(STAMP, timezone.utc))
    with pytest.raises(DnseError, match="Missing DNSE"):
        normalize_rows([], sessions_for(), contract, NOW)
    with pytest.raises(DnseError, match="Unexpected"):
        normalize_rows([(STAMP + 1, 12, 13, 11, 12, 10)], sessions_for(), contract, NOW)


@pytest.fixture
def local_folder():
    root = PROJECT_ROOT / "tests" / f"dnse-test-{uuid4().hex}"
    root.mkdir()
    try:
        yield root
    finally:
        for file in root.iterdir():
            file.unlink()
        root.rmdir()


@pytest.fixture
def cli_args(local_folder):
    contract = local_folder / "contract.toml"
    contract.write_text(
        '[dnse]\nreference="test fixture"\ndate_header="X-Aux-Date"\nsigned_date_field="date"\nrequest_target="path"\n'
        'storage_provider_reference="fixture only"\nprice_basis_provider_reference="fixture only"\n'
        'confirmation_scope="FPT/HOSE/D1"\n'
        'price_unit="THOUSAND_VND"\nvolume_unit="shares"\nprice_basis="unadjusted"\n'
        'timestamp_anchor="utc_midnight"\nfrom_boundary="inclusive"\nto_boundary="inclusive"\n', encoding="utf-8",
    )
    schedule = local_folder / "sessions.csv"
    schedule.write_text(
        "session_date,opened_at,closed_at\n2024-01-02,2024-01-02T09:00:00+07:00,"
        "2024-01-02T15:00:00+07:00\n", encoding="utf-8",
    )
    config = local_folder / "application.toml"
    text = (PROJECT_ROOT / "config/application.toml").read_text(encoding="utf-8-sig")
    watchlist = (PROJECT_ROOT / "config/watchlist.yaml").resolve().as_posix()
    config.write_text(text.replace("../data/vietnam_stock.sqlite3", "test.sqlite3").replace(
        '"watchlist.yaml"', f'"{watchlist}"',
    ), encoding="utf-8")
    return ["fetch", "--live", "--contract", str(contract), "--sessions", str(schedule),
            "--config", str(config)]


def test_cli_mock_fetch_readback_and_repeat(cli_args, local_folder, monkeypatch, capsys):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: CREDENTIALS)
    monkeypatch.setattr(DnseClient, "_request", lambda *_: (200, None, sample()))
    assert dnse_cli.main(cli_args) == 0
    assert json.loads(capsys.readouterr().out)["storage"]["inserted"] == 1
    assert dnse_cli.main(cli_args) == 0
    assert json.loads(capsys.readouterr().out)["storage"]["unchanged"] == 1
    rows = read_dnse_daily(local_folder / "test.sqlite3", "FPT", "HOSE")
    assert len(rows) == 1 and rows[0]["close_vnd"] == 12000


def test_missing_credentials_stops_before_request(cli_args, monkeypatch, capsys):
    def unavailable():
        raise CredentialConfigurationError("Missing DNSE_API_KEY")
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", unavailable)
    monkeypatch.setattr(DnseClient, "_request", lambda *_: pytest.fail("Unexpected API request"))
    with pytest.raises(SystemExit) as error:
        dnse_cli.main(cli_args)
    assert error.value.code == 1
    assert "Missing DNSE_API_KEY" in capsys.readouterr().err


def test_conflict_rolls_back_batch(local_folder):
    database = local_folder / "test.sqlite3"
    contract = {"timestamp_anchor": "utc_midnight", "price_unit": "VND"}
    bar = normalize_rows(parse_ohlc(sample()).rows, sessions_for(), contract, NOW)[0]
    other = date(2024, 1, 3)
    next_bar = normalize_rows(
        [(STAMP + 86400, 12, 13, 11, 12, 10)], sessions_for(other), contract, NOW,
    )[0]
    conflict = normalize_rows(parse_ohlc(sample(c=[13])).rows, sessions_for(), contract, NOW)[0]
    save_dnse_daily(database, "FPT", "HOSE", "unadjusted", [bar], NOW)
    with pytest.raises(sqlite3.IntegrityError):
        save_dnse_daily(database, "FPT", "HOSE", "unadjusted", [next_bar, conflict], NOW)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT close_vnd FROM market_candles").fetchall() == [(12,)]


def test_sdk_ohlc_profile_signature():
    # Fixed synthetic vector derived from openapi-sdk/python/dnse/api/common.py.
    headers = sign_ohlc(
        CREDENTIALS, query="symbol=FPT&type=STOCK&resolution=1D",
        date_header="X-Aux-Date", signed_date_field="x-aux-date", sign_query=False,
        version="2026-07-23", now=NOW, nonce="a" * 32,
    )
    assert headers["X-Aux-Date"] == "Thu, 04 Jan 2024 00:00:00 +0000"
    assert headers["version"] == "2026-07-23"
    assert headers["X-Signature"] == (
        'Signature keyId="fixture-key",algorithm="hmac-sha256",'
        'headers="(request-target) x-aux-date",'
        'signature="%2BHRmrYhLNI4HUI0%2B25DhlsRp35zuhN49hd%2FsfdgQGIo%3D",'
        f'nonce="{"a" * 32}"'
    )


@pytest.mark.parametrize("cursor", [None, False, -1, "0"])
def test_invalid_next_time(cursor):
    with pytest.raises(DnseError, match="nextTime"):
        parse_ohlc(sample(nextTime=cursor))


def test_missing_next_time():
    payload = json.loads(sample())
    del payload["nextTime"]
    with pytest.raises(DnseError, match="schema"):
        parse_ohlc(json.dumps(payload).encode())


def test_hose_calendar_has_no_weekends_or_extra_holidays():
    from vietnam_stock_bot.providers.dnse_data import load_sessions

    sessions = load_sessions(PROJECT_ROOT / "config/hose-sessions.csv")
    assert len(sessions) == 247
    assert all(day.year == 2026 and day.weekday() < 5 for day in sessions)
    for holiday in ("2026-01-02", "2026-01-10", "2026-08-22", "2026-11-24"):
        assert date.fromisoformat(holiday) not in sessions
    recent = sorted(day for day in sessions if day <= date(2026, 11, 27))[-10:]
    assert [day.day for day in recent] == [13, 16, 17, 18, 19, 20, 23, 25, 26, 27]


def test_unverified_contract_blocks_before_credentials_or_http(monkeypatch, capsys):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: pytest.fail("credentials loaded"))
    monkeypatch.setattr(DnseClient, "_request", lambda *_: pytest.fail("HTTP called"))
    with pytest.raises(SystemExit) as error:
        dnse_cli.main(["smoke", "--live", "--contract", str(PROJECT_ROOT / "config/dnse-contract.toml"),
                       "--sessions", str(PROJECT_ROOT / "config/hose-sessions.csv")])
    assert error.value.code == 1
    assert "Unverified DNSE contract fields:" in capsys.readouterr().err


@pytest.fixture
def buffered_args(cli_args):
    from pathlib import Path

    contract = Path(cli_args[cli_args.index("--contract") + 1])
    original = contract.read_text(encoding="utf-8")
    contract.write_text(
        original.replace('from_boundary="inclusive"', 'from_boundary=""')
        .replace('to_boundary="inclusive"', 'to_boundary=""')
        + '\n[dnse.buffered_window]\nprice_unit="THOUSAND_VND"\nvolume_unit="shares"\n'
        'timestamp_anchor="session_open"\nprice_basis="adjusted"\n'
        'price_basis_provider_reference="mock confirmation of price basis"\n'
        'storage_provider_reference="mock confirmation of storage permission"\n',
        encoding="utf-8",
    )
    schedule = Path(cli_args[cli_args.index("--sessions") + 1])
    with schedule.open("a", encoding="utf-8") as stream:
        stream.write("2024-01-03,2024-01-03T09:00:00+07:00,2024-01-03T15:00:00+07:00\n")
    return [*cli_args, "--mode", "buffered_window"]


def buffered_response(stamps, *, cursor=0, close=12):
    count = len(stamps)
    return sample(
        t=stamps, o=[12] * count, h=[13] * count, l=[11] * count,
        c=[close] * count, v=[10] * count, nextTime=cursor,
    )


OPEN = STAMP + 7200
NEXT_OPEN = OPEN + 86400


@pytest.mark.parametrize("inclusive", [True, False], ids=["inclusive", "exclusive"])
def test_buffered_import_matches_exact_sessions(buffered_args, local_folder, monkeypatch, capsys, inclusive):
    from urllib.parse import parse_qs

    def request(self, query, headers):
        fields = parse_qs(query)
        start, end = int(fields["from"][0]), int(fields["to"][0])
        assert (start, end) == (OPEN - 1, NEXT_OPEN + 1)
        stamps = [stamp for stamp in (OPEN, NEXT_OPEN)
                  if start < stamp < end or (inclusive and stamp in (start, end))]
        return 200, None, buffered_response(stamps)

    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: CREDENTIALS)
    monkeypatch.setattr(DnseClient, "_request", request)
    assert dnse_cli.main(buffered_args) == 0
    assert json.loads(capsys.readouterr().out)["storage"]["inserted"] == 2
    assert dnse_cli.main(buffered_args) == 0
    assert json.loads(capsys.readouterr().out)["storage"]["unchanged"] == 2
    rows = read_dnse_daily(local_folder / "test.sqlite3", "FPT", "HOSE")
    assert [(row["opened_at_utc"], row["close_vnd"], row["price_basis"]) for row in rows] == [
        (OPEN, 12000, "adjusted"), (NEXT_OPEN, 12000, "adjusted"),
    ]


@pytest.mark.parametrize(("body", "message"), [
    (buffered_response([OPEN]), "Missing DNSE reference sessions"),
    (buffered_response([OPEN, NEXT_OPEN, OPEN + 3600]), "Unexpected or duplicate"),
    (buffered_response([OPEN, OPEN]), "Duplicate DNSE OHLC timestamp"),
    (buffered_response([OPEN, NEXT_OPEN], cursor=NEXT_OPEN), "pagination contract is unverified"),
    (buffered_response([OPEN, NEXT_OPEN + 1]), "Unexpected or duplicate"),
    (buffered_response([OPEN, NEXT_OPEN + 86400]), "outside requested range"),
    (buffered_response([OPEN, NEXT_OPEN], close=14), "Invalid DNSE OHLC price range"),
    (b'{"t":[]}', "Invalid DNSE OHLC response schema"),
])
def test_invalid_buffered_batch_never_writes(buffered_args, local_folder, monkeypatch, capsys, body, message):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: CREDENTIALS)
    monkeypatch.setattr(DnseClient, "_request", lambda *_: (200, None, body))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(buffered_args)
    assert message in capsys.readouterr().err
    assert not (local_folder / "test.sqlite3").exists()


def test_buffered_fetch_rejects_open_reference_session(buffered_args, local_folder, monkeypatch, capsys):
    schedule = local_folder / "sessions.csv"
    with schedule.open("a", encoding="utf-8") as stream:
        stream.write("2099-01-02,2099-01-02T09:00:00+07:00,2099-01-02T15:00:00+07:00\n")
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: pytest.fail("credentials loaded"))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(buffered_args)
    assert "requires closed reference sessions" in capsys.readouterr().err
    assert not (local_folder / "test.sqlite3").exists()


def test_buffered_import_rolls_back_on_second_candle_conflict(buffered_args, local_folder, monkeypatch, capsys):
    database = local_folder / "test.sqlite3"
    contract = {"timestamp_anchor": "session_open", "price_unit": "THOUSAND_VND"}
    existing = normalize_rows(
        parse_ohlc(buffered_response([NEXT_OPEN], close=13)).rows,
        sessions_for(date(2024, 1, 3)), contract, NOW,
    )
    save_dnse_daily(database, "FPT", "HOSE", "adjusted", existing, NOW)
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: CREDENTIALS)
    monkeypatch.setattr(DnseClient, "_request", lambda *_: (
        200, None, buffered_response([OPEN, NEXT_OPEN]),
    ))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(buffered_args)
    assert "rolled back" in capsys.readouterr().err
    rows = read_dnse_daily(database, "FPT", "HOSE")
    assert [(row["opened_at_utc"], row["close_vnd"]) for row in rows] == [(NEXT_OPEN, 13000)]


def test_strict_import_still_requires_endpoint_boundaries(buffered_args, monkeypatch, capsys):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: pytest.fail("credentials loaded"))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main(buffered_args[:-2])
    assert "from_boundary, to_boundary" in capsys.readouterr().err


def test_buffered_production_contract_blocked_before_credentials(monkeypatch, capsys):
    monkeypatch.setattr(dnse_cli, "load_dnse_credentials", lambda: pytest.fail("credentials loaded"))
    monkeypatch.setattr(DnseClient, "_request", lambda *_: pytest.fail("HTTP called"))
    with pytest.raises(SystemExit, match="1"):
        dnse_cli.main([
            "smoke", "--live", "--mode", "buffered_window", "--contract",
            str(PROJECT_ROOT / "config/dnse-contract.toml"), "--sessions",
            str(PROJECT_ROOT / "config/hose-sessions.csv"),
        ])
    error = capsys.readouterr().err
    assert "price_basis_provider_reference" in error and "storage_provider_reference" in error
