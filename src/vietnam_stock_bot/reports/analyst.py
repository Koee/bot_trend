"""Company news, source-grounded report and optional analyst CLI."""

import argparse
import sqlite3
import sys
import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlsplit

from ..history import MARKET_TZ
from ..market.time_window import reporting_dates
from ..notifications.formatter import Notice, format_html_notice
from ..settings import PROJECT_ROOT, load_settings
from ..storage.watchlist import list_watchlist
from .cli import company_view, financial_path
from .documents import catalog, extract, fetch, store
from .openai_analyst import analyze, cached_selection, schema, status
from . import gemini_analyst
from ..runtime_config import load_runtime
from .valuation import valuation
from .market_context import market_context

KEYWORDS = {
    "VEA":"VEAM liên doanh ô tô cổ tức", "VIC":"Vingroup bất động sản xe điện nợ vay",
    "HPG":"Hòa Phát thép HRC Dung Quất sản lượng", "TCB":"Techcombank CASA tín dụng nợ xấu",
    "MBB":"MB Bank tín dụng CASA nợ xấu", "FPT":"Tập đoàn FPT CNTT xuất khẩu hợp đồng",
    "ACB":"Ngân hàng Á Châu CASA NIM nợ xấu", "BID":"BIDV tín dụng dự phòng tăng vốn",
    "VIB":"Ngân hàng Quốc tế VIB bán lẻ tín dụng", "MSN":"Masan tiêu dùng WinCommerce nợ vay",
    "VNM":"Vinamilk sữa xuất khẩu sản lượng", "MWG":"Thế Giới Di Động Bách Hóa Xanh cửa hàng",
    "LPB":"LPBank tín dụng huy động nợ xấu", "ACV":"Cảng hàng không Việt Nam Long Thành hành khách",
    "SAB":"Sabeco bia tiêu thụ chi phí", "SCS":"Saigon Cargo Service hàng hóa ga hàng không",
    "BMP":"Nhựa Bình Minh ống nhựa PVC nguyên liệu",
}


def research_plan(entries, as_of, days):
    start, end = reporting_dates(as_of, days)
    return [
        {"symbol": entry.symbol, "exchange": entry.exchange, "sector": entry.group,
         "window": [str(start), str(end)], "discovery_sources": [
             "Công bố doanh nghiệp", "HOSE hoặc HNX theo sàn", "VSDC", "Nguồn vĩ mô chính thức",
         ], "query": (
             f"{entry.symbol} {KEYWORDS.get(entry.symbol, entry.symbol)} · ngành {entry.group} · "
             f"công bố, kết quả kinh doanh, sự kiện và thay đổi chính sách từ {start} đến {end}"
         )}
        for entry in entries if entry.enabled
    ]


def research_priority(reports):
    rows = []
    for report in reports:
        checked = sum(item["verification_status"] == "BODY_CHECKED" for item in report["news"])
        financial = report["data_completeness"]["financial"] == "EXTRACTED"
        valuation_ready = report["valuation"]["status"] == "VALID"
        rows.append({"symbol": report["symbol"], "verified_news": checked, "financial": financial,
                     "valuation_complete": valuation_ready, "references": report["source_refs"],
                     "score": int(bool(checked)) + int(financial) + int(valuation_ready)})
    return sorted(rows, key=lambda row: (-row["score"], row["symbol"]))


def answer(report, question):
    if not isinstance(question, str) or not question.strip() or len(question) > 300:
        raise ValueError("Câu hỏi cần từ 1 đến 300 ký tự")
    normalized = "".join(c for c in unicodedata.normalize("NFD", question.casefold().replace("đ", "d"))
                         if not unicodedata.combining(c))
    metrics = {row["code"]: row for row in report["valuation"]["metrics"]}
    facts, scenarios = [], []
    refs = set()
    if re.search(r"\bp\s*/\s*[eb]\b|dinh gia|\beps\b|\bbvps\b", normalized):
        labels = {"pe":"P/E hiện tại", "pb":"P/B hiện tại", "eps_ttm":"EPS TTM", "bvps":"BVPS",
                  "pe_1y":"P/E lịch sử 1 năm", "pe_3y":"P/E lịch sử 3 năm", "pe_5y":"P/E lịch sử 5 năm",
                  "pe_peer":"P/E nhóm tương đồng", "pe_market":"P/E thị trường"}
        for code, label in labels.items():
            row = metrics[code]
            facts.append(f"{label} · {row['value'] if row['value'] is not None else 'INSUFFICIENT_DATA'}")
            refs.update(row.get("references", []))
        scenarios.append("Đối chiếu tăng trưởng, chất lượng lợi nhuận, nợ và khả năng tạo tiền cùng với P/E.")
    else:
        for item in report["news"]:
            if item["verification_status"] == "BODY_CHECKED":
                facts.append(f"{item['published_at'][:10]} · {item['summary'] or item['title']} "
                             f"({item['potential_impact']})")
                refs.add(item["url"])
        if "rung lac" in normalized or "tai sao" in normalized or "bien dong gia" in normalized:
            scenarios.append("Chưa đủ dữ liệu giá đã nghiệm thu và bằng chứng để giải thích biến động.")
        if report["symbol"] == "HPG" and any(word in normalized for word in ("thep", "nguyen lieu", "rui ro")):
            scenarios.append("Nếu giá bán thép giảm nhanh hơn chi phí quặng và than, biên lợi nhuận có thể thu hẹp. "
                             "Cần đối chiếu giá đầu vào, tồn kho, sản lượng và biên gộp kỳ kế tiếp.")
        if not scenarios:
            scenarios.append("Theo dõi công bố tiếp theo và kiểm tra tác động định lượng.")
    return {"symbol": report["symbol"], "as_of": report["as_of"], "question": question,
            "facts": facts or ["Chưa có dữ kiện đã xác minh cho câu hỏi trong cửa sổ này."],
            "inference": "Quan hệ nhân quả với giá cần được kiểm chứng bằng bằng chứng độc lập.",
            "scenarios": scenarios, "references": sorted(refs)}


def news_items(documents, as_of, days):
    first, last = reporting_dates(as_of, days)
    seen = set()
    result = []
    for doc in sorted(documents, key=lambda d: datetime.fromisoformat(d["published_at"]), reverse=True):
        published = datetime.fromisoformat(doc["published_at"])
        if doc["status"] != "EXTRACTED" or published > as_of or not first <= published.astimezone(MARKET_TZ).date() <= last:
            continue
        keys = {doc["url"], re.sub(r"\W+", "", doc["title"].casefold()),
                doc.get("syndication_id", doc["hash"])}
        if seen & keys:
            continue
        seen.update(keys)
        result.append({"symbol":doc["symbol"],"title":doc["title"],"source":urlsplit(doc["url"]).hostname,
                       "url":doc["url"],"published_at":doc["published_at"],"retrieved_at":doc["retrieved_at"],
                       "summary":doc.get("summary"),"relevance":"ISSUER",
                       "potential_impact":doc.get("impact","UNVERIFIED"),
                       "impact_timeframe":doc.get("impact_timeframe","UNVERIFIED"),
                       "evidence_reference":{"url":doc["url"],"hash":doc["hash"],"location":"Nội dung công bố",
                                             "anchor":doc.get("evidence")},
                       "verification_status":"BODY_CHECKED" if doc.get("evidence") or doc.get("metrics") else "UNVERIFIED",
                       "attribution":doc.get("attribution")})
    return result


def company(settings, symbol, as_of, days, *, mock=False):
    view, _ = company_view(settings,symbol,as_of,days,mock=mock,sessions=PROJECT_ROOT/"config/hose-sessions.csv")
    news=news_items(view["recent"],as_of,days)
    facts=[]
    for doc in view["financial"]:
        if doc["status"]!="EXTRACTED":
            continue
        for code,row in doc["metrics"].items():
            facts.append({"id":"F"+str(len(facts)), "symbol":symbol, "code":code, "value":row["value"],
                          "available_at":doc["published_at"], "period":doc["period_start"]+"/"+doc["period_end"],
                          "scope":doc["scope"],"currency":doc["currency"] if row["unit"]=="VND" else None,
                          "status":"VERIFIED","source":"ISSUER","reference":doc["url"]})
    # Optional reviewed observations are independent of the DNSE and MOCK stores.
    observations=reviewed_facts() if not mock else []
    facts.extend(observations)
    values=valuation(facts,as_of,symbol)
    sections={
        "summary":"Nhận định theo dữ liệu có nguồn và ngày công bố.",
        "technical":"DNSE đang khóa. Chỉ báo mô phỏng chỉ dùng khi chọn MOCK.",
        "valuation":"Chưa đủ giá và EPS/BVPS cùng cơ sở." if values["status"]!="VALID" else "Đã có P/E từ đầu vào tương thích.",
        "financial":"Xem kỳ và phạm vi của từng số liệu.",
        "news":"Tin công bố là bằng chứng sự kiện. Quan hệ với biến động giá chưa xác minh.",
        "context":"Chưa có nguồn đã xác nhận cho chỉ số, độ rộng toàn thị trường, khối ngoại và vĩ mô.",
        "positive":"Theo dõi tăng trưởng và khả năng chuyển thành dòng tiền.",
        "negative":"Theo dõi suy giảm biên lợi nhuận và mức nợ.",
        "risks":"Xem các trường còn thiếu và độ mới của dữ liệu.",
        "watch":"Kiểm tra báo cáo kế tiếp và dữ kiện xác nhận.",
        "bull":"Kịch bản tích cực nếu tăng trưởng được xác nhận và chuyển thành dòng tiền.",
        "neutral":"Kịch bản trung tính nếu dữ kiện mới chưa đủ thay đổi nhận định.",
        "bear":"Kịch bản tiêu cực nếu biên lợi nhuận hoặc dòng tiền suy yếu.",
    }
    margin=next((item for item in values["metrics"] if item["code"]=="net_margin" and item["value"] is not None),None)
    if margin:
        sections["financial"]=f"Tỷ lệ lợi nhuận ròng trên doanh thu công bố là {margin['value']}% cho cùng kỳ và phạm vi."
    if news:
        sections["summary"]=f"Có {len(news)} công bố trong cửa sổ. {sections['valuation']}"
    reviewed=approved_facts(observations,symbol,as_of)
    provider=ai_provider()
    selection=(gemini_analyst.cached_selection(usage_path(settings),reviewed,as_of)
               if provider=="gemini" else cached_selection(usage_path(settings),reviewed,as_of)
               if provider=="openai" else None)
    references={doc["url"] for doc in view["financial"]}|{row["url"] for row in news}
    if selection:
        by_id={fact["id"]:fact for fact in reviewed}
        labels={"observe":"Theo dõi","positive":"Yếu tố thuận lợi","negative":"Yếu tố bất lợi",
                "uncertain":"Chưa đủ căn cứ"}
        for section,item in selection.items():
            if item["evidence"]:
                details=[by_id[key] for key in item["evidence"]]
                references.update(fact["reference"] for fact in details)
                sections[section]+=" "+labels[item["stance"]]+": "+" · ".join(
                    f"{fact['code']} = {fact['value']} ({fact['reference']})" for fact in details)
    return {"symbol":symbol,"as_of":as_of.isoformat(),"window":view["window"],"news":news,
            "financial":view["analysis"]["facts"],"valuation":values,"analysis":sections,
            "technical":view["analysis"]["technical_reference"],"mode":provider.upper()+"_GROUNDED" if selection else "RULE_BASED",
            "data_completeness":{"news":"AVAILABLE" if news else "NO_DATA","financial":view["status"],
                                 "valuation":values["status"],"market_context":"NO_DATA"},
            "market_context":market_context(as_of),
            "source_refs":sorted(references),
            "ai_usage":provider_status(settings,as_of), "keywords":KEYWORDS.get(symbol,symbol)}


def ai_provider():
    import os

    provider=os.getenv("AI_PROVIDER","gemini")
    if provider=="openai" and os.getenv("AI_FREE_ONLY","true")=="false" and os.getenv("AI_ALLOW_PAID")=="true":
        return "openai"
    return "gemini" if provider=="gemini" else "rule_based"


def provider_status(settings,now):
    if ai_provider()=="openai":
        return {"provider":"openai",**status(usage_path(settings))}
    return {**gemini_analyst.status(usage_path(settings),now),"selected_provider":ai_provider()}


def usage_path(settings):
    return settings.database.with_suffix(".analyst.sqlite3")


def reviewed_facts():
    path=PROJECT_ROOT/"config/valuation-facts.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def approved_facts(rows,symbol,as_of):
    return [dict(row,id=f"F{i}") for i,row in enumerate(rows) if row["symbol"]==symbol
            and row.get("status")=="VERIFIED" and row.get("external_ai_allowed") is True
            and row.get("source")=="PUBLIC_APPROVED" and datetime.fromisoformat(row["available_at"])<=as_of]


def preview(entries, reports, as_of):
    lines=["Watchlist: "+", ".join(entry.symbol for entry in entries if entry.enabled)]
    for report in reports:
        lines.extend([f"{report['symbol']} · {' – '.join(report['window'])} · {report['mode']}",
                      f"Định giá: {report['valuation']['status']} · Tin: {len(report['news'])}",
                      report["analysis"]["summary"]])
        for row in report["news"][:2]:
            lines.extend([row["title"]+" · "+row["potential_impact"],row["url"]])
            if row.get("attribution"):
                lines.append(row["attribution"])
    return format_html_notice(Notice("financial_report","Công bố doanh nghiệp",as_of,"PREVIEW","\n".join(lines)))


def collect(entries, now, days, *, should_stop=None):
    first,last=reporting_dates(now,days)
    enabled={entry.symbol for entry in entries if entry.enabled}
    results=[]
    for row in catalog():
        if should_stop is not None and should_stop():
            break
        if row["symbol"] not in enabled or row["kind"]!="news" or row["permission"]!="personal_noncommercial":
            continue
        if not first.isoformat()<=row["published"][:10]<=last.isoformat():
            continue
        try:
            doc=extract(row,fetch(row),datetime.now(timezone.utc))
            results.append(doc)
        except (ValueError,OSError) as error:
            results.append({"symbol":row["symbol"],"url":row["url"],"status":"FAILED","reason":str(error)})
    return results


def collect_and_store(settings, entries, now, days, *, should_stop=None):
    documents=collect(entries,now,days,should_stop=should_stop) if should_stop else collect(entries,now,days)
    for doc in documents:
        if doc["status"]!="FAILED":
            doc["inserted"]=store(financial_path(settings),doc)
    return {"documents":documents,"coverage":collection_coverage(entries,documents)}


def collection_coverage(entries, documents):
    approved = {source["symbol"] for source in catalog() if source["kind"] == "news"
                and source["permission"] == "personal_noncommercial"}
    rows = []
    for entry in entries:
        if not entry.enabled:
            continue
        outcomes = [doc for doc in documents if doc["symbol"] == entry.symbol]
        verified = sum(doc["status"] == "EXTRACTED" for doc in outcomes)
        errors = [doc["reason"] for doc in outcomes if doc["status"] == "FAILED"]
        coverage = ("VERIFIED_PARTIAL" if verified else "ACCESS_ERROR" if errors else
                    "NO_ARTICLE_IN_REVIEWED_CATALOG" if entry.symbol in approved else "SOURCE_COVERAGE_INSUFFICIENT")
        rows.append({"symbol": entry.symbol, "status": coverage, "verified": verified, "errors": errors})
    return rows


def main(argv):
    parser=argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli analyst")
    commands=parser.add_subparsers(dest="task",required=True)
    for task in ("report","preview","news","coverage","openai","gemini","gemini-check","gemini-setup-key",
                 "usage","schema","ask","research","search-plan",
                 "market-context","market-preview"):
        args=commands.add_parser(task)
        if task in {"report","preview","openai","ask"}:
            args.add_argument("--symbol", action="append", type=str.upper, required=True)
        if task in {"report","preview","news","ask","research","search-plan","openai"}:
            args.add_argument("--days",type=int,choices=(7,14,30),default=7)
        if task=="news":
            args.add_argument("--public",action="store_true",required=True)
        if task=="openai":
            args.add_argument("--approved-paid",action="store_true",required=True)
            args.add_argument("--web-search",action="store_true")
            args.add_argument("--one-request", action="store_true", help="Fresh acceptance attempt, without retries")
        if task in {"gemini","gemini-check"}:
            if task=="gemini":
                args.add_argument("--symbol",type=str.upper,required=True)
            args.add_argument("--approved-free",action="store_true",required=True)
        if task=="ask":
            args.add_argument("--question", required=True)
            args.add_argument("--telegram-preview", action="store_true")
    args=parser.parse_args(argv)
    try:
        load_runtime()
        if args.task=="gemini-setup-key":
            from getpass import GetPassWarning, getpass
            from warnings import catch_warnings, simplefilter
            from ..credentials import save_gemini_key

            if not sys.stdin.isatty():
                raise ValueError("GEMINI_KEY_SETUP_REQUIRES_INTERACTIVE_TERMINAL")
            with catch_warnings():
                simplefilter("error", GetPassWarning)
                try:
                    save_gemini_key(getpass("Gemini API key: "))
                except GetPassWarning:
                    raise ValueError("GEMINI_HIDDEN_INPUT_UNAVAILABLE") from None
            print("GEMINI_KEY_SAVED")
            return 0
        settings=load_settings()
        now=datetime.now(timezone.utc)
        if args.task=="gemini-check":
            try:
                output=gemini_analyst.connection_test(usage_path(settings),now,approved=args.approved_free)
            except (ValueError,OSError,sqlite3.Error) as error:
                print(json.dumps({"provider_error":str(error) if isinstance(error,ValueError)
                                  else "GEMINI_LEDGER_UNAVAILABLE",
                                  "quota":gemini_analyst.status(usage_path(settings),now)}))
                return 1
            print(json.dumps(output))
            return 0
        _,entries=list_watchlist(settings)
        if args.task=="usage":
            output=provider_status(settings,now)
        elif args.task=="gemini":
            if args.symbol not in {entry.symbol for entry in entries if entry.enabled}:
                raise ValueError("SYMBOL_NOT_ENABLED")
            facts=approved_facts(reviewed_facts(),args.symbol,now)
            try:
                provider=gemini_analyst.analyze(usage_path(settings),facts,now,approved=args.approved_free)
            except (ValueError, sqlite3.Error, OSError) as error:
                code = str(error) if isinstance(error, ValueError) else "GEMINI_LEDGER_UNAVAILABLE"
                output={"provider_error":code,"report":company(settings,args.symbol,now,7)}
                print(json.dumps(output,default=str))
                return 1
            output={"provider":provider,"report":company(settings,args.symbol,now,7)}
        elif args.task=="schema":
            output=schema(["F0"])
        elif args.task=="market-context":
            output=market_context(now)
        elif args.task=="market-preview":
            context=market_context(now)
            reports=[company(settings, entry.symbol, now, 7) for entry in entries if entry.enabled]
            by_symbol={row["symbol"]:row for row in reports}
            selected=[by_symbol[row["symbol"]] for row in research_priority(reports) if row["score"]][:3]
            lines=["Watchlist · "+str(len(reports))+" mã",
                   "Dữ kiện thị trường: độ phủ một phần", "Giá D1 và sức mạnh tương đối: chưa đủ dữ liệu",
                   *[f"{row['code']} · {row['value']} · {row['url']}" for row in context["rows"] if "value" in row]]
            for report in selected:
                lines.extend([report["symbol"],*[report["analysis"][part] for part in (
                    "valuation","financial","positive","negative","risks","watch")]])
                for news in report["news"][:2]:
                    lines.extend([news["title"]+" · "+news["potential_impact"],news["url"]])
                    if news.get("attribution"):
                        lines.append(news["attribution"])
                lines.extend(report["source_refs"][:3])
            print(format_html_notice(Notice("financial_report","Nguồn công khai đã đối chiếu",now,
                                            "PREVIEW · BỐI CẢNH MỘT PHẦN","\n".join(lines))))
            return 0
        elif args.task=="search-plan":
            output=research_plan(entries,now,args.days)
        elif args.task=="research":
            output=research_priority([company(settings,entry.symbol,now,args.days)
                                      for entry in entries if entry.enabled])
        elif args.task=="coverage":
            configured={item["symbol"] for item in catalog() if item["kind"]=="news"
                        and item["permission"]=="personal_noncommercial"}
            output=[{"symbol":entry.symbol,"exchange":entry.exchange,"keywords":KEYWORDS.get(entry.symbol,entry.symbol),
                     "news_adapter":"REVIEWED_SOURCES" if entry.symbol in configured else "NO_ADAPTER",
                     "topic_coverage":company(settings,entry.symbol,now,7)["data_completeness"]}
                    for entry in entries if entry.enabled]
        elif args.task=="news":
            output=collect_and_store(settings,entries,now,args.days)
        else:
            from .openai_analyst import config

            limit=int(config()["AI_MAX_DETAILED_STOCKS"] or 5)
            if not 1<=limit<=5 or not 1<=len(args.symbol)<=limit or len(set(args.symbol))!=len(args.symbol):
                raise ValueError("INVALID_DETAILED_STOCK_LIMIT")
            if args.task=="ask":
                if len(args.symbol)!=1:
                    raise ValueError("Chọn một mã để hỏi")
                output=answer(company(settings,args.symbol[0],now,args.days),args.question)
                if args.telegram_preview:
                    lines=["Dữ kiện",*output["facts"],"Suy luận",output["inference"],
                           "Kịch bản và điều kiện",*output["scenarios"],*output["references"]]
                    print(format_html_notice(Notice("financial_report","Analyst · dữ liệu cục bộ",now,
                                                    "PREVIEW","\n".join(lines),symbol=output["symbol"])))
                    return 0
            elif args.task=="openai":
                if ai_provider()!="openai":
                    raise ValueError("AI_PAID_POLICY_BLOCKED")
                if args.one_request and len(args.symbol)!=1:
                    raise ValueError("One request requires exactly one symbol")
                if not all(s in {e.symbol for e in entries if e.enabled} for s in args.symbol):
                    raise ValueError("SYMBOL_NOT_ENABLED")
                if args.web_search:
                    # No account, DNSE, or document contents are passed to Web Search.
                    plans={row["symbol"]:row for row in research_plan(entries,now,args.days)}
                    output=[{"symbol":s,"window":plans[s]["window"],**analyze(
                        usage_path(settings),[],approved=args.approved_paid,search_query=plans[s]["query"],
                        one_request=args.one_request
                    )} for s in args.symbol]
                else:
                    rows=reviewed_facts()
                    output=[]
                    for symbol in args.symbol:
                        facts=approved_facts(rows,symbol,now)
                        review=analyze(usage_path(settings),facts,approved=args.approved_paid,
                                       one_request=args.one_request)
                        report=company(settings,symbol,now,7)
                        output.append({"report":report,"provider":review})
            else:
                output=[company(settings,symbol,now,args.days) for symbol in args.symbol]
                if args.task=="preview":
                    print(preview(entries,output,now))
                    return 0
        print(json.dumps(output,default=str))
        return 0
    except (ValueError,OSError) as error:
        parser.exit(1,f"{error}\n")
