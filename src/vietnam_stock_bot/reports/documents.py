"""Reviewed public disclosures and immutable financial document extraction."""

import hashlib
import json
import logging
import re
import socket
import ssl
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import date, datetime, time as wall_time, timezone
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from ..history import MARKET_TZ
from ..settings import PROJECT_ROOT

CATALOG = PROJECT_ROOT / "config/report-sources.json"
AGENT = "BotTrendResearch"
LIMIT = 12_000_000
MAX_PDF_BYTES = 24_000_000
UNITS = {"VND": 1, "million_VND": 10**6, "billion_VND": 10**9, "shares": 1, "VND/share": 1,
         "tonnes": 1, "million_tonnes": 10**6, "%": 1}
SCHEMA = """CREATE TABLE IF NOT EXISTS disclosures(
    symbol TEXT NOT NULL, exchange TEXT NOT NULL, mode TEXT NOT NULL,
    url TEXT NOT NULL, hash TEXT NOT NULL, period_end TEXT NOT NULL,
    kind TEXT NOT NULL, scope TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(symbol, exchange, mode, url, hash, period_end, kind, scope)
) STRICT;"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def document_limit(source):
    limit = source.get("max_bytes", LIMIT)
    ceiling = MAX_PDF_BYTES if source["format"] == "pdf" else LIMIT
    if type(limit) is not int or not 0 < limit <= ceiling:
        raise ValueError("DOCUMENT_LIMIT_INVALID")
    return limit


def read_bounded(stream, limit):
    data = bytearray()
    while len(data) <= limit:
        chunk = stream.read(min(65_536, limit + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    if not 0 < len(data) <= limit:
        raise ValueError("DOCUMENT_SIZE_INVALID")
    return bytes(data)


def fetch(source):
    url = source["url"]
    parsed = urlsplit(url)
    if (source.get("permission") != "personal_noncommercial" or parsed.scheme != "https"
            or parsed.username or parsed.password or parsed.port is not None
            or parsed.hostname not in {"fpt.com", "www.hoaphat.com.vn", "file.hoaphat.com.vn", "acb.com.vn"}):
        raise ValueError("SOURCE_PERMISSION_BLOCKED")
    limit = document_limit(source)
    opener = build_opener(NoRedirect())

    def read(target, max_bytes):
        for attempt in range(2):
            time.sleep(1)
            try:
                with opener.open(Request(target, headers={"User-Agent": AGENT}), timeout=12) as response:
                    declared = response.headers.get("Content-Length", "")
                    if declared.isdecimal() and int(declared) > max_bytes:
                        raise ValueError("DOCUMENT_SIZE_INVALID")
                    data = read_bounded(response, max_bytes)
                    return data, response.headers.get_content_type()
            except HTTPError as error:
                if attempt == 0 and error.code in (500, 502, 503, 504):
                    continue
                raise ValueError(f"SOURCE_HTTP_{error.code}") from None
            except (URLError, TimeoutError) as error:
                if attempt:
                    cause = getattr(error, "reason", error)
                    tag = ("DNS" if isinstance(cause, socket.gaierror) else
                           "TLS" if isinstance(cause, ssl.SSLError) else
                           "TIMEOUT" if isinstance(cause, TimeoutError) else
                           "ACCESS_DENIED" if isinstance(cause, PermissionError) else "TRANSPORT")
                    raise ValueError(f"SOURCE_{tag}_ERROR") from None
        raise AssertionError("unreachable")

    robots = RobotFileParser()
    try:
        rules, _ = read(f"https://{parsed.netloc}/robots.txt", LIMIT)
        robots.parse(rules.decode("utf-8", errors="replace").splitlines())
    except ValueError as error:
        if str(error) != "SOURCE_HTTP_404":
            raise
        robots.parse([])
    if not robots.can_fetch(AGENT, url) or (robots.crawl_delay(AGENT) or 0) > 1 or robots.request_rate(AGENT):
        raise ValueError("SOURCE_ROBOTS_POLICY_BLOCKED")

    if source.get("transport") == "playwright":
        assets = source.get("browser_resources", [])
        if any(urlsplit(asset).scheme != "https" or urlsplit(asset).netloc != parsed.netloc
               or not robots.can_fetch(AGENT, asset) for asset in assets):
            raise ValueError("SOURCE_BROWSER_RESOURCE_BLOCKED")
        try:
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("render.mjs")), url, json.dumps(assets),
                 source.get("ready_selector", "body")], check=True,
                capture_output=True, timeout=25,
            )
        except (OSError, subprocess.SubprocessError) as error:
            reason = "PLAYWRIGHT_SPAWN_EPERM" if "EPERM" in str(getattr(error, "stderr", "")) else "PLAYWRIGHT_UNAVAILABLE"
            raise ValueError(reason) from None
        data, media = result.stdout, "text/html"
    else:
        data, media = read(url, limit)
    expected = "application/pdf" if source["format"] == "pdf" else "text/html"
    if media != expected or not 0 < len(data) <= limit:
        raise ValueError("DOCUMENT_TYPE_INVALID")
    logging.getLogger(__name__).info("Collected %s document from %s", source["symbol"], parsed.hostname)
    return data


class DocumentText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = set()
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template"}:
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)


class DocumentLinks(DocumentText):
    """Discover candidates for review without following links."""

    def __init__(self, index):
        super().__init__()
        self.index = index
        self.links = {}
        self.current = None
        self.title = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "a" and not self.hidden:
            href = dict(attrs).get("href")
            if href:
                resolved = urljoin(self.index["url"], href)
                parsed = urlsplit(resolved)
                if (parsed.scheme == "https" and parsed.netloc in self.index["link_hosts"]
                        and parsed.path.startswith(tuple(self.index["link_prefixes"]))):
                    self.current = parsed._replace(query="", fragment="").geturl()
                    self.title.clear()

    def handle_data(self, data):
        if self.current and not self.hidden:
            self.title.append(data)

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == "a" and self.current:
            title = " ".join(" ".join(self.title).split())
            self.links.setdefault(self.current, title[:240])
            self.current = None


def discover(index, data):
    parser = DocumentLinks(index)
    parser.feed(data.decode("utf-8-sig"))
    return [{"url": url, "title": title, "index": index["url"], "status": "REVIEW_REQUIRED"}
            for url, title in list(parser.links.items())[:50]]


def extract(source, data, now, *, mock=False):
    if now.utcoffset() is None:
        raise ValueError("Clock requires an offset")
    if source["format"] == "pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("DOCUMENT_TYPE_INVALID")
        try:
            import pymupdf
        except ImportError:
            raise ValueError("PDF_DEPENDENCY_MISSING: PyMuPDF") from None
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.needs_pass or len(document) > 300:
                raise ValueError("PDF_ACCESS_OR_SIZE_BLOCKED")
            sections = [(f"Trang {index}", page.get_text()) for index, page in enumerate(document, 1)]
    else:
        parser = DocumentText()
        parser.feed(data.decode("utf-8-sig"))
        sections = [("HTML", " ".join(parser.chunks))]
    published = source["published"]
    publication = (datetime.combine(date.fromisoformat(published), wall_time.max, MARKET_TZ)
                   if len(published) == 10 else datetime.fromisoformat(published))
    start = date.fromisoformat(source["period_start"])
    end = date.fromisoformat(source["period_end"])
    if (publication.utcoffset() is None or publication > now or start > end
            or end > publication.astimezone(MARKET_TZ).date()):
        raise ValueError("PUBLICATION_OR_PERIOD_INVALID")
    if source["scope"] not in {"consolidated", "standalone", "unknown"} or source["currency"] != "VND":
        raise ValueError("UNSUPPORTED_SCOPE_OR_CURRENCY")

    if source.get("evidence") and not any(
        source["evidence"].casefold() in " ".join(content.split()).casefold() for _, content in sections
    ):
        raise ValueError("SOURCE_DOCUMENT_IDENTITY_UNVERIFIED")
    metrics = {}
    field_errors = {}
    for code, spec in source.get("fields", {}).items():
        matches = []
        for section, content in sections:
            if spec.get("page") and section != f"Trang {spec['page']}":
                continue
            for match in re.finditer(spec["pattern"], " ".join(content.split()), re.IGNORECASE):
                matches.append((section, match.group(1)))
        if len(matches) != 1:
            field_errors[code] = "AMBIGUOUS_FIELD" if matches else "MISSING_FIELD"
            continue
        section, token = matches[0]
        if token.startswith("(") and token.endswith(")"):
            token = "-" + token[1:-1]
        if not re.fullmatch(r"-?(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+)(?:,[0-9]+)?", token):
            field_errors[code] = "INVALID_NUMBER"
            continue
        unit = spec["unit"]
        value = Decimal(token.replace(".", "").replace(",", ".")) * UNITS[unit]
        normalized_unit = "VND" if unit.endswith("VND") else "tonnes" if unit.endswith("tonnes") else unit
        metrics[code] = {"value": str(value), "unit": normalized_unit, "source_unit": unit,
                         "status": "MOCK" if mock else "EXTRACTED",
                         "locator": f"{section} · {spec['label']}", "source": source["url"]}
        if "period_type" in spec:
            metrics[code]["period_type"] = spec["period_type"]
    return {
        **{key: source[key] for key in ("symbol", "exchange", "company", "sector", "url", "kind", "scope", "currency",
                                        "period_start", "period_end", "title")},
        "attribution": source.get("attribution"),
        "permission": source.get("permission"),
        "published_at": publication.isoformat(), "publication_precision": "date" if len(published) == 10 else "timestamp",
        "retrieved_at": now.isoformat(), "hash": hashlib.sha256(data).hexdigest(),
        "status": "MOCK" if mock else "EXTRACTED" if metrics or source["kind"] == "news" else "UNVERIFIED",
        "metrics": metrics, "field_errors": field_errors,
        **{key: source[key] for key in ("summary", "impact", "impact_timeframe", "evidence", "syndication_id",
                                       "period_type", "basis", "opening_matches_period")
           if key in source},
    }


def store(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        identity = (report["symbol"], report["exchange"], report["status"], report["url"],
                    report["period_end"], report["kind"], report["scope"])
        old = db.execute(
            """SELECT payload FROM disclosures WHERE symbol=? AND exchange=? AND mode=? AND url=?
               AND period_end=? AND kind=? AND scope=?""", identity,
        )
        latest = max((json.loads(row[0]) for row in old),
                     key=lambda item: datetime.fromisoformat(item["retrieved_at"]), default=None)
        if latest is not None and _content(latest) == _content(report):
            return False
        return bool(db.execute("INSERT OR IGNORE INTO disclosures VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (report["symbol"], report["exchange"], report["status"], report["url"], report["hash"],
                                report["period_end"], report["kind"], report["scope"],
                                json.dumps(report, ensure_ascii=False))).rowcount)


def _content(report):
    return report["period_start"], report["published_at"], report["title"], report["metrics"]


def read(path, symbol, exchange, as_of, *, mock=False):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='disclosures'").fetchone():
            return []
        rows = db.execute("SELECT payload FROM disclosures WHERE symbol=? AND exchange=? AND (mode='MOCK')=?",
                          (symbol, exchange, mock))
        results = [json.loads(row[0]) for row in rows]
    ordered = sorted(results, key=lambda report: datetime.fromisoformat(report["retrieved_at"]))
    seen = set()
    versions = {}
    visible = []
    for report in ordered:
        key = tuple(report[field] for field in ("url", "period_start", "period_end", "kind", "scope"))
        published = datetime.fromisoformat(report["published_at"])
        retrieved = datetime.fromisoformat(report["retrieved_at"])
        signature = json.dumps(_content(report), sort_keys=True)
        if versions.get(key) == signature:
            continue
        # Later bytes at the same publication URL are only known from their retrieval.
        if published <= as_of and (key not in seen or retrieved <= as_of):
            visible.append(report)
        seen.add(key)
        versions[key] = signature
    return visible


def catalog():
    return json.loads(CATALOG.read_text(encoding="utf-8-sig"))
