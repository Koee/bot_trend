"""Financial collection and local reporting commands."""

import argparse
import json
import re
from urllib.parse import urlsplit
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from ..chart_cli import stock_report
from ..settings import PROJECT_ROOT, load_settings
from ..storage.watchlist import list_watchlist
from .documents import UNITS, catalog, discover, document_limit, extract, fetch, read, read_bounded, store
from .coverage import import_reviewed, record_attempt
from .financial import report_view, telegram_preview


def fixture_reports(symbol, now):
    path = PROJECT_ROOT / "tests/fixtures/reports/financial.json"
    for spec in json.loads(path.read_text(encoding="utf-8")):
        if spec["symbol"] != symbol:
            continue
        fields = dict(chunk.split(":") for chunk in spec["data"].split(";"))
        source = spec | {
            "exchange": "HOSE", "company": symbol + " · fixture", "url": f"fixture:financial/{symbol}",
            "title": f"{symbol} · tài liệu mô phỏng", "format": "html", "currency": "VND",
            "published": "2026-11-23", "period_start": "2026-07-01", "period_end": "2026-09-30",
            "fields": {key: {"pattern": rf"\b{key}=([\d.,]+)", "label": key,
                             "unit": "million_tonnes" if key == "steel_output" else "billion_VND"}
                       for key in fields},
        }
        data = "<p>" + " ".join(f"{key}={escape(value)}" for key, value in fields.items()) + "</p>"
        retrieved = datetime.fromisoformat("2026-11-25T13:00:00+07:00")
        if now >= datetime.fromisoformat("2026-11-24T00:00:00+07:00"):
            yield extract(source, data.encode(), retrieved, mock=True)


def financial_path(settings):
    return settings.database.with_suffix(".financial.sqlite3")


def company_view(settings, symbol, as_of, days, *, mock=False, sessions=None):
    _, entries = list_watchlist(settings)
    selected = [entry for entry in entries if entry.symbol == symbol and entry.enabled]
    if len(selected) != 1:
        raise ValueError("Chọn một mã đang theo dõi và có sàn xác định")
    entry = selected[0]
    reports = list(fixture_reports(symbol, as_of)) if mock else read(
        financial_path(settings), symbol, entry.exchange, as_of,
    )
    technical = None
    if mock and sessions:
        technical = stock_report(settings, sessions, as_of, days, {"symbol": symbol, "exchange": entry.exchange})
    view = report_view(reports, symbol=symbol, exchange=entry.exchange, sector=entry.group,
                       as_of=as_of, days=days, technical=technical, mock=mock)
    view["adapter"] = next((item["permission"] for item in catalog()
                            if (item["symbol"], item.get("exchange")) == (symbol, entry.exchange)), "NO_ADAPTER")
    return view, entries


def main(argv):
    parser = argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli financial")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("sources", "collect", "discover", "report", "preview", "import-pdf", "import-reviewed"):
        command = sub.add_parser(name)
        if name not in {"sources","import-reviewed"}:
            command.add_argument("--symbol", type=str.upper, required=True)
        if name == "import-reviewed":
            command.add_argument("--symbol", type=str.upper)
        if name in {"collect", "discover"}:
            command.add_argument("--public", action="store_true", required=True,
                                 help="Authorize read-only HTTP collection from the reviewed catalog")
        if name == "collect":
            command.add_argument("--format", choices=("html", "pdf"), default="html")
        if name == "import-pdf":
            command.add_argument("--file", type=Path, required=True)
            command.add_argument("--official-copy", action="store_true", required=True)
            command.add_argument("--source-url", help="Select an exact PDF from the reviewed source catalog")
            command.add_argument("--profile", type=Path, help="Local JSON describing an official PDF and its fields")
            command.add_argument("--local-use-authorized", action="store_true",
                                 help="Attest that local extraction and storage of the official copy are permitted")
        if name in {"report", "preview"}:
            command.add_argument("--mock", action="store_true")
            command.add_argument("--days", type=int, choices=(7, 14, 30), default=7)
            command.add_argument("--as-of", type=datetime.fromisoformat)
    args = parser.parse_args(argv)
    try:
        now = datetime.now(timezone.utc)
        settings = load_settings()
        if args.command == "sources":
            output = [{key: item[key] for key in ("symbol", "url", "permission", "kind")} for item in catalog()]
        elif args.command == "import-reviewed":
            output = [{key: report[key] for key in ("symbol","url","period_end","inserted")}
                      for report in import_reviewed(financial_path(settings), now, args.symbol)]
        elif args.command == "discover":
            indexes = [item for item in catalog() if item["symbol"] == args.symbol and item["kind"] == "source_index"
                       and item["permission"] == "personal_noncommercial"]
            if not indexes:
                raise ValueError("SOURCE_PERMISSION_BLOCKED_OR_NO_ADAPTER")
            output = [candidate for index in indexes for candidate in discover(index, fetch(index))]
        elif args.command == "import-pdf":
            matches = [item for item in catalog() if item["symbol"] == args.symbol and item["format"] == "pdf"
                       and (item["permission"] == "personal_noncommercial" or args.local_use_authorized)
                       and (not args.source_url or item["url"] == args.source_url)
                       and all(key in item for key in ("scope", "currency", "period_start", "period_end", "published"))]
            if args.profile:
                if not args.local_use_authorized or args.source_url:
                    raise ValueError("PDF_PROFILE_REQUIRES_LOCAL_PERMISSION")
                profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
                _, entries = list_watchlist(settings)
                entry = next((item for item in entries if item.symbol == args.symbol and item.enabled), None)
                if not isinstance(profile, dict) or not entry:
                    raise ValueError("PDF_PROFILE_INVALID")
                required = ("company", "url", "title", "scope", "period_start", "period_end", "published")
                if any(not isinstance(profile.get(key), str) or not profile[key].strip() for key in required):
                    raise ValueError("PDF_PROFILE_INVALID")
                url = urlsplit(profile["url"])
                fields = profile.get("fields", {})
                date_basis = profile.get("date_basis", "published")
                if (url.scheme != "https" or not url.hostname or url.username is not None
                        or profile["scope"] not in {"consolidated", "standalone"}
                        or profile.get("period_type") not in {"QUARTER", "YTD", "FY"}
                        or date_basis not in {"published", "observed_by"}
                        or date_basis == "observed_by" and len(profile["published"]) == 10
                        or not isinstance(fields, dict)
                        or any(not isinstance(spec, dict) or not {"pattern", "unit", "label"} <= spec.keys()
                               or any(not isinstance(spec[key], str) for key in ("pattern", "unit", "label"))
                               or spec["unit"] not in UNITS
                               for spec in fields.values())):
                    raise ValueError("PDF_PROFILE_INVALID")
                for spec in fields.values():
                    if re.compile(spec["pattern"]).groups != 1:
                        raise ValueError("PDF_PROFILE_FIELD_PATTERN_REQUIRES_ONE_CAPTURE")
                matches = [{key: profile[key] for key in (*required, "period_type")} | {
                    "symbol": entry.symbol, "exchange": entry.exchange, "sector": entry.group,
                    "currency": "VND", "format": "pdf", "kind": "financial", "fields": fields,
                    "permission": "user_attested_local_copy", "max_bytes": profile.get("max_bytes", 12_000_000),
                    "date_basis": date_basis,
                }]
            if len(matches) != 1:
                raise ValueError("PDF_SOURCE_NOT_REVIEWED")
            with args.file.open("rb") as stream:
                output = extract(matches[0], read_bounded(stream, document_limit(matches[0])), now)
            output["provenance"] = "USER_SUPPLIED_OFFICIAL_COPY"
            output["date_basis"] = matches[0].get("date_basis", "published")
            output["external_ai_allowed"] = False
            output["status"] = "UNVERIFIED"
            for metric in output["metrics"].values():
                metric["status"] = "UNVERIFIED"
            output["inserted"] = store(financial_path(settings), output)
        elif args.command == "collect":
            if args.format == "pdf":
                from importlib.util import find_spec

                if find_spec("pymupdf") is None:
                    raise ValueError("PDF_DEPENDENCY_MISSING: PyMuPDF")
            selected = [item for item in catalog()
                        if item["symbol"] == args.symbol and item["permission"] == "personal_noncommercial"
                        and item["format"] == args.format and item["kind"] != "source_index"]
            if not selected:
                raise ValueError("SOURCE_PERMISSION_BLOCKED_OR_NO_ADAPTER")
            output = []
            failed = False
            for source in selected:
                try:
                    data = fetch(source)
                    report = extract(source, data, datetime.now(timezone.utc))
                except (OSError, ValueError) as error:
                    failed = True
                    reason = str(error)
                    if source["kind"]!="news":
                        record_attempt(financial_path(settings), source, datetime.now(timezone.utc),
                                       reason if reason.startswith(("SOURCE_", "PLAYWRIGHT_")) else "PARSER_ERROR")
                    output.append({"url": source["url"], "status": "COLLECTION_FAILED", "reason": str(error)})
                    continue
                inserted = store(financial_path(settings), report)
                if source["kind"]!="news":
                    record_attempt(financial_path(settings), source, datetime.now(timezone.utc),
                                   "EXTRACTED" if report["status"] == "EXTRACTED" else "PARSER_ERROR")
                output.append(report | {"inserted": inserted})
            print(json.dumps(output))
            return int(failed)
        else:
            as_of = args.as_of or now
            if as_of.utcoffset() is None or as_of > now:
                raise ValueError("as_of phải có múi giờ và không được ở tương lai")
            view, entries = company_view(settings, args.symbol, as_of, args.days, mock=args.mock,
                                         sessions=PROJECT_ROOT / "config/hose-sessions.csv")
            if args.command == "preview":
                print(telegram_preview(entries, view, as_of))
                return 0
            output = view
        print(json.dumps(output))
        return 0
    except (ValueError, OSError, re.error) as error:
        parser.exit(1, f"{error}\n")
