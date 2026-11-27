"""Financial collection and local reporting commands."""

import argparse
import json
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from ..chart_cli import stock_report
from ..settings import PROJECT_ROOT, load_settings
from ..storage.watchlist import list_watchlist
from .documents import catalog, discover, extract, fetch, read, store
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
    for name in ("sources", "collect", "discover", "report", "preview", "import-pdf"):
        command = sub.add_parser(name)
        if name != "sources":
            command.add_argument("--symbol", type=str.upper, required=True)
        if name in {"collect", "discover"}:
            command.add_argument("--public", action="store_true", required=True,
                                 help="Authorize read-only HTTP collection from the reviewed catalog")
        if name == "collect":
            command.add_argument("--format", choices=("html", "pdf"), default="html")
        if name == "import-pdf":
            command.add_argument("--file", type=Path, required=True)
            command.add_argument("--official-copy", action="store_true", required=True)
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
        elif args.command == "discover":
            indexes = [item for item in catalog() if item["symbol"] == args.symbol and item["kind"] == "source_index"
                       and item["permission"] == "personal_noncommercial"]
            if not indexes:
                raise ValueError("SOURCE_PERMISSION_BLOCKED_OR_NO_ADAPTER")
            output = [candidate for index in indexes for candidate in discover(index, fetch(index))]
        elif args.command == "import-pdf":
            matches = [item for item in catalog() if item["symbol"] == args.symbol
                       and item["format"] == "pdf" and item["permission"] == "personal_noncommercial"]
            if len(matches) != 1:
                raise ValueError("PDF_SOURCE_NOT_REVIEWED")
            if args.file.stat().st_size > 12_000_000:
                raise ValueError("DOCUMENT_SIZE_INVALID")
            output = extract(matches[0], args.file.read_bytes(), now)
            output["provenance"] = "USER_SUPPLIED_OFFICIAL_COPY"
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
                    output.append({"url": source["url"], "status": "COLLECTION_FAILED", "reason": str(error)})
                    continue
                inserted = store(financial_path(settings), report)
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
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
