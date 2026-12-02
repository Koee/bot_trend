"""Company news, source-grounded report and optional analyst CLI."""

import argparse
import sqlite3
import sys
import hashlib
import json
import re
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from ..history import MARKET_TZ
from ..market.time_window import reporting_dates
from ..notifications.formatter import Notice, format_html_notice
from ..settings import PROJECT_ROOT, load_settings
from ..storage.watchlist import list_watchlist
from .cli import company_view, financial_path
from .documents import catalog, extract, fetch, store
from .coverage import LABELS, REASONS, PERIOD_LABELS, document_facts, financial_coverage, record_attempt, source_state
from ..market.workflow import provider_status as market_provider_status
from .openai_analyst import analyze, cached_selection, schema, status
from . import gemini_analyst
from ..runtime_config import load_runtime
from .valuation import fact_order, price_reason, valuation
from .market_context import market_context
from .digest import KINDS, local_digest
from .opportunity import rank_opportunities, watchlist_candidates

NEWS_LABELS = {
    "NO_RECENT_NEWS": "Chưa có tin đã đối chiếu trong cửa sổ từ danh mục đang dùng.",
    "SOURCE_NOT_CONFIGURED": "Chưa đăng ký nguồn tin.",
    "SOURCE_PERMISSION_PENDING": "Nguồn tin đang chờ xác nhận quyền thu thập.",
    "SOURCE_TLS_ERROR": "Nguồn tin gặp lỗi xác minh TLS.",
    "SOURCE_TRANSPORT_ERROR": "Nguồn tin gặp lỗi truy cập.",
    "PARSER_ERROR": "Chưa trích xuất được tin có thể đối chiếu.",
}


def news_state(symbol, verified, outcomes, sources):
    candidates = [row for row in sources if row["symbol"] == symbol and row["kind"] in {"news", "news_index"}]
    errors = [row["reason"] for row in outcomes if row.get("status") == "FAILED"]
    if verified:
        status = "AVAILABLE"
    elif errors:
        reason = errors[0]
        status = ("SOURCE_TLS_ERROR" if reason == "SOURCE_TLS_ERROR" else
                  "SOURCE_PERMISSION_PENDING" if "BLOCKED" in reason or reason in {"SOURCE_HTTP_403", "SOURCE_HTTP_401"} else
                  "SOURCE_TRANSPORT_ERROR" if reason.startswith(("SOURCE_", "PLAYWRIGHT_")) else "PARSER_ERROR")
        if reason == "SOURCE_DOCUMENT_IDENTITY_UNVERIFIED":
            status = "PARSER_ERROR"
    elif any(row["kind"] == "news" and row["permission"] == "personal_noncommercial" for row in candidates):
        status = "NO_RECENT_NEWS"
    else:
        status = "SOURCE_PERMISSION_PENDING" if candidates else "SOURCE_NOT_CONFIGURED"
    return {"status": status, "verified": verified, "errors": errors, "sources": candidates}


def saved_news_state(path, symbol, news, as_of, days):
    recent = []
    start, _ = reporting_dates(as_of, days)
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='news_attempts'").fetchone():
                latest = {}
                for url, reason in db.execute(
                    "SELECT url, reason FROM news_attempts WHERE symbol=? AND at>=? AND at<=? ORDER BY at DESC",
                    (symbol, str(start), as_of.astimezone(MARKET_TZ).isoformat()),
                ):
                    latest.setdefault(url, reason)
                recent = [{"status": "FAILED", "reason": reason} for reason in latest.values() if reason != "EXTRACTED"]
    return news_state(symbol, len(news), recent, catalog())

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
        missing={}
        for code, label in labels.items():
            row = metrics[code]
            if row["value"] is not None:
                facts.append(_metric_line(row))
            else:
                reason=REASONS.get(row.get("reason"),"Thiếu đầu vào tương thích")
                missing.setdefault(reason,[]).append(label)
            refs.update(row.get("references", []))
        facts.extend(f"{', '.join(fields)} · {reason}" for reason,fields in missing.items())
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
        if (doc["status"] != "EXTRACTED" or doc.get("kind","news") not in {"earnings","news"}
                or doc.get("date_basis")=="observed_by" or published > as_of
                or not first <= published.astimezone(MARKET_TZ).date() <= last):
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
    news_diagnostics = saved_news_state(financial_path(settings), symbol, news, as_of, days)
    context = market_context(as_of)
    facts=document_facts(view["financial"])
    # Optional reviewed observations are independent of the DNSE and MOCK stores.
    observations=reviewed_facts() if not mock else []
    facts.extend(observations)
    values=valuation(facts,as_of,symbol)
    consolidated = [doc for doc in view["financial"] if doc["scope"] == "consolidated"]
    financial_status, diagnostics = source_state(financial_path(settings),symbol,consolidated,as_of)
    scoped = [row for row in facts if row.get("symbol")==symbol and row.get("status")=="VERIFIED"
              and row.get("source") not in {None,"MOCK","DNSE"} and (row.get("period") or row["code"] == "price")
              and datetime.fromisoformat(row["available_at"])<=as_of]
    metrics, covered, expected = financial_coverage(view["sector"],scoped,values,financial_status,diagnostics)
    for row in metrics:
        row["reason_text"] = REASONS.get(row.get("reason"))
        row["required_labels"] = [LABELS[key] for key in row.get("required", []) if key in LABELS]
    guard = market_provider_status(PROJECT_ROOT/"config/dnse-contract.toml")
    price = max((row for row in scoped if row["code"]=="price" and row["value"] is not None and row.get("reference")),
                key=fact_order, default=None)
    price_status = (price_reason(price, as_of) or "VERIFIED_INPUTS") if price else (
        guard if guard=="CONTRACT_BLOCKED" else "MISSING_MARKET_PRICE")
    latest = max((row for row in consolidated if row["status"] == "EXTRACTED"),
                 key=lambda row:(row["period_end"], row["kind"] == "financial", row["published_at"]),default=None)
    standalone = max((row for row in view["financial"] if row["status"] == "EXTRACTED" and row["scope"] == "standalone"),
                     key=lambda row: (row["period_end"], row["published_at"]), default=None)
    standalone_metrics = document_facts([standalone], scope="standalone") if standalone else []
    if standalone:
        for source in diagnostics:
            if source["url"] == standalone["url"]:
                source.update(status="STANDALONE_ONLY", permission=standalone.get("permission", "local_reviewed_facts"))
    sections={
        "summary":"Nhận định theo dữ liệu có nguồn và ngày công bố.",
        "technical":"DNSE đang khóa. Chưa có xu hướng từ giá đã nghiệm thu." if guard=="CONTRACT_BLOCKED"
        else "Chưa có xu hướng từ giá đã nghiệm thu trong báo cáo này.",
        "valuation":"Chưa đủ giá và EPS/BVPS cùng cơ sở." if values["status"]!="VALID" else "Đã có hệ số từ đầu vào tương thích.",
        "financial":"Đọc NIM, CASA và nợ xấu theo định nghĩa của từng ngân hàng." if view["sector"]=="banking"
        else "Đối chiếu tăng trưởng với biên lợi nhuận, dòng tiền và nợ vay.",
        "news":"Tin công bố là bằng chứng sự kiện. Quan hệ với biến động giá chưa xác minh.",
        "context":"Chưa có nguồn đã xác nhận cho chỉ số, độ rộng toàn thị trường, khối ngoại và vĩ mô.",
        "positive":"Theo dõi tăng trưởng và khả năng chuyển thành dòng tiền.",
        "negative":"Theo dõi suy giảm biên lợi nhuận và mức nợ.",
        "risks":"Theo dõi chất lượng tín dụng và chi phí vốn." if view["sector"]=="banking"
        else "Theo dõi biên lợi nhuận, nợ vay và khả năng chuyển lợi nhuận thành tiền.",
        "watch":"Đối chiếu báo cáo hợp nhất kế tiếp với kỳ tương đương và nguồn giá đã nghiệm thu.",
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
    references.update(row["url"] for row in context["rows"]
                      if row["status"] in {"OFFICIAL_SESSION_SNAPSHOT", "OFFICIAL_PERIOD_STATISTIC"})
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
            "company":(latest or standalone or {}).get("company", symbol),"sector":view["sector"],
            "coverage":{"financial_status":financial_status,"metrics":metrics,"covered":covered,"expected":expected,
                        "financial_document_status":"EARNINGS_ONLY" if financial_status == "EXTRACTED" and not any(
                            doc["kind"] == "financial" and doc["status"] == "EXTRACTED" for doc in consolidated
                        ) else "STANDALONE_ONLY" if standalone and not latest else financial_status,
                        "price_status":price_status,
                        "valuation_status":"AVAILABLE" if any(row["code"] in {"pe","pb"} and row["value"] is not None
                                                                for row in values["metrics"]) else price_status
                        if price_status!="VERIFIED_INPUTS" else "INCOMPATIBLE_BASIS",
                        "latest_period":latest["period_end"] if latest else None,
                        "standalone_period":standalone["period_end"] if standalone else None,
                        "latest_update":max((doc["retrieved_at"] for doc in consolidated),
                                            default=standalone["retrieved_at"] if standalone else None),
                        "sources":diagnostics},
            "reported_metrics":[row for row in scoped if row["code"] in {"eps_reported","pretax_growth",
                                                                       "parent_profit_growth","weighted_shares"}],
            "standalone_metrics":standalone_metrics,
            "accounting_note":next((doc["comparison_note"] for doc in view["financial"]
                                    if doc.get("comparison_note")),None),
            "financial":view["analysis"]["facts"],"valuation":values,"analysis":sections,
            "technical":view["analysis"]["technical_reference"],"mode":provider.upper()+"_GROUNDED" if selection else "RULE_BASED",
            "gemini_eligibility":"AVAILABLE" if reviewed else "NO_APPROVED_EVIDENCE",
            "data_completeness":{"news":news_diagnostics["status"],"financial":view["status"],
                                 "valuation":values["status"],"market_context":context["status"]},
            "market_context":context,"news_diagnostics":news_diagnostics,
            "source_refs":sorted(references),
            "ai_fallback_reason":None if selection else (
                "Chưa có dữ kiện đủ quyền gửi Gemini." if not reviewed else "Chưa có bản tổng hợp Gemini đã xác minh."),
            "ai_usage":provider_status(settings,as_of), "keywords":KEYWORDS.get(symbol,symbol)}


def coverage_rows(settings, as_of, days=7):
    _, entries = list_watchlist(settings)
    rows = []
    for entry in entries:
        if not entry.enabled:
            continue
        report = company(settings,entry.symbol,as_of,days)
        price_status = report["coverage"]["price_status"]
        rows.append({"symbol":entry.symbol,"exchange":entry.exchange,
                     "news_status":report["news_diagnostics"]["status"],
                     "technical_status":price_status if price_status in {"CONTRACT_BLOCKED", "STALE_MARKET_PRICE"} else "NO_DATA",
                     "gemini_eligibility":report["gemini_eligibility"],
                     **report["coverage"]})
    return rows


def _metric_line(row):
    code = row["code"]
    value = Decimal(str(row["value"]))
    suffix = row.get("unit") or (
        "%" if code in {"roe","roa","net_margin","gross_margin","revenue_growth","profit_growth"} else
        "VND/cổ phiếu" if code in {"eps_ttm","bvps"} else "lần" if code.startswith(("pe","pb")) else "VND"
    )
    precision = 2
    if suffix == "VND" and abs(value)>=10**9:
        value /= 10**9
        suffix = "tỷ đồng"
    elif suffix == "shares":
        suffix, precision = "cổ phiếu", 0
    elif suffix == "VND/share":
        suffix = "VND/cổ phiếu"
    formatted=f"{value:,.{precision}f}".translate(str.maketrans({",":".",".":","}))
    period = (row.get("period") or "").split("/")[-1]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}",period):
        period = "/".join(reversed(period.split("-")))
    kind = PERIOD_LABELS.get(row.get("period_type"))
    stamp = " · ".join(part for part in (kind,period) if part)
    return f"{LABELS[code]} {formatted} {suffix}" + (f" ({stamp})" if stamp else "")


def evaluation_lines(report, *, valuation_only=False):
    from ..notifications.formatter import GROUPS

    coverage=report["coverage"]
    industry=GROUPS.get(report["sector"], report["sector"])
    stamp=datetime.fromisoformat(report["as_of"]).astimezone(MARKET_TZ).strftime("%H:%M · %d/%m/%Y")
    lines=[f"{report['symbol']} · {report['company']}",f"{industry} · {stamp}"]
    metrics={row["code"]:row for row in coverage["metrics"]}
    for row in report["reported_metrics"]:
        current=metrics.get(row["code"])
        if current is None or (row["period"],row["available_at"])>(current["period"],current["available_at"]):
            metrics[row["code"]]=row
    business=("revenue","operating_income","pretax_profit","net_profit","parent_profit","revenue_growth",
              "operating_income_growth","pretax_growth","profit_growth","parent_profit_growth","gross_margin","net_margin")
    health=("assets","equity","borrowings","operating_cash","shares_outstanding","roe","roa","nim","npl_ratio",
            "casa","credit_growth_reported","credit_cost","provision_coverage")
    value=("eps_reported","eps_ttm","bvps","pe","pb","pe_1y","pe_3y","pe_5y","pe_peer","pe_market")
    sections=(("Định giá",value),) if valuation_only else (
        ("Kết quả kinh doanh",business),("Sức khỏe tài chính",health),("Định giá",value))
    if not valuation_only:
        standalone_lines = [_metric_line(row) for row in report.get("standalone_metrics", [])
                            if row["code"] in {*business, *health, "eps_reported"}]
        if standalone_lines:
            lines.extend(["", "Dữ kiện công bố riêng lẻ", *standalone_lines])
    for title,codes in sections:
        available=[_metric_line(metrics[code]) for code in codes
                   if code in metrics and metrics[code]["value"] is not None]
        lines.extend(["",title,*available] if available else ["",title,"Chưa có chỉ tiêu đủ căn cứ."])
    if not valuation_only:
        lines.extend(["","Xu hướng kỹ thuật",report["analysis"]["technical"],
                      "Tin tức và triển vọng",*[item["title"] for item in report["news"][:2]]])
        if not report["news"]:
            lines.append(NEWS_LABELS.get(report.get("news_diagnostics", {}).get("status"),
                                         "Chưa có tin đã đối chiếu trong cửa sổ."))
        context = report.get("market_context", {})
        historical = [row for row in context.get("rows", []) if row["status"] == "OFFICIAL_PERIOD_STATISTIC"]
        session = next((row for row in context.get("rows", [])
                        if row["code"] == "VN-Index" and row["status"] == "OFFICIAL_SESSION_SNAPSHOT"), None)
        lines.append("Bối cảnh thị trường")
        if session:
            lines.append(f"Thống kê phiên {session['period']} có trên Dashboard cục bộ.")
        lines.extend(f"{row['code']} · {row['value']} · công bố {row['published_date']}" for row in historical[:1])
        if not historical:
            lines.append("Chưa có thống kê theo kỳ đã đối chiếu.")
        lines.extend(["Rủi ro",report["analysis"]["risks"],"Điều kiện cần quan sát",report["analysis"]["watch"]])
        if report["accounting_note"]:
            lines.append(report["accounting_note"])
    groups={}
    for row in coverage["metrics"]:
        if row["value"] is not None or valuation_only and row["code"] not in value:
            continue
        reason=row["reason_text"]
        if reason:
            groups.setdefault(reason,[]).append(row)
    lines.extend(["","Dữ liệu cần bổ sung"])
    for reason,rows in groups.items():
        labels = [row["label"] for row in rows]
        names=", ".join(labels[:3])
        remainder=f" và {len(labels)-3} chỉ tiêu" if len(labels)>3 else ""
        required = list(dict.fromkeys(label for row in rows for label in row.get("required_labels", [])
                                      if label not in labels))
        extra = " · Cần " + ", ".join(required[:2]).lower() if required and len(groups) <= 5 else ""
        lines.append(f"{names}{remainder} · {reason}{extra}")
    if report.get("ai_fallback_reason"):
        lines.append("Tổng hợp cục bộ. " + report["ai_fallback_reason"])
    lines.extend(["Nguồn dữ liệu",f"{len(report['source_refs'])} tham chiếu · Chi tiết ở nút nguồn."
                  if report["source_refs"] else "Chưa có công bố đã lưu cho mã này."])
    lines.extend(dict.fromkeys(item["attribution"] for item in coverage["sources"] if item.get("attribution")))
    return lines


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


def collect(entries, now, days, *, should_stop=None, skip_urls=()):
    first,last=reporting_dates(now,days)
    enabled={entry.symbol for entry in entries if entry.enabled}
    results=[]
    for row in catalog():
        if should_stop is not None and should_stop():
            break
        if row["symbol"] not in enabled or row["kind"]!="news" or row["permission"]!="personal_noncommercial":
            continue
        if row["url"] in skip_urls:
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
    from .documents import read

    path = financial_path(settings)
    skipped = {
        doc["url"] for entry in entries if entry.enabled for doc in read(path, entry.symbol, entry.exchange, now)
        if doc["kind"] == "news" and doc["status"] == "EXTRACTED"
    }
    deferred = {}
    first, last = reporting_dates(now, days)
    enabled = {entry.symbol for entry in entries if entry.enabled}
    eligible = {row["url"] for row in catalog() if row["kind"] == "news" and row["symbol"] in enabled
                and row["permission"] == "personal_noncommercial"
                and first.isoformat() <= row["published"][:10] <= last.isoformat()}
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='news_attempts'").fetchone():
                cutoff = (now.astimezone(MARKET_TZ) - timedelta(hours=6)).isoformat()
                for url, reason in db.execute(
                    "SELECT url,reason FROM news_attempts WHERE at>=? AND at<=? ORDER BY at DESC",
                    (cutoff, now.astimezone(MARKET_TZ).isoformat()),
                ):
                    if url in eligible and url not in skipped and reason != "EXTRACTED":
                        deferred[url] = reason
                    skipped.add(url)
    documents=collect(entries,now,days,should_stop=should_stop,skip_urls=skipped)
    for doc in documents:
        if doc["status"]!="FAILED":
            doc["inserted"]=store(path,doc)
        record_attempt(path, doc, datetime.now(timezone.utc),
                       doc["reason"] if doc["status"] == "FAILED" else
                       "EXTRACTED" if doc["status"] == "EXTRACTED" else "PARSER_ERROR", news=True)
    return {"documents":documents,"coverage":collection_coverage(entries,documents),
            "cooldown_errors": list(deferred.values())}


def collection_coverage(entries, documents):
    sources = catalog()
    rows = []
    for entry in entries:
        if not entry.enabled:
            continue
        outcomes = [doc for doc in documents if doc["symbol"] == entry.symbol]
        verified = sum(doc["status"] == "EXTRACTED" for doc in outcomes)
        rows.append({"symbol": entry.symbol, **news_state(entry.symbol, verified, outcomes, sources)})
    return rows


def main(argv):
    parser=argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli analyst")
    commands=parser.add_subparsers(dest="task",required=True)
    for task in ("report","preview","news","coverage","openai","gemini","gemini-check","gemini-setup-key",
                 "usage","schema","ask","research","search-plan","data-coverage","evaluation-preview",
                 "market-context","market-preview","digest-preview","opportunity-preview"):
        args=commands.add_parser(task)
        if task in {"report","preview","openai","ask","evaluation-preview"}:
            args.add_argument("--symbol", action="append", type=str.upper, required=True)
        if task in {"report","preview","news","ask","research","search-plan","openai"}:
            args.add_argument("--days",type=int,choices=(7,14,30),default=7)
        if task=="news":
            args.add_argument("--public",action="store_true",required=True)
        if task == "digest-preview":
            args.add_argument("--slot", choices=KINDS, required=True)
            args.add_argument("--as-of", type=datetime.fromisoformat)
        if task == "opportunity-preview":
            args.add_argument("--input", type=Path, help="Offline file with reviewed component scores or isolated MOCK scores")
            args.add_argument("--weights", type=Path, help="Optional JSON weight percentages, summing to 100")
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
        elif args.task=="data-coverage":
            output=coverage_rows(settings,now)
        elif args.task=="evaluation-preview":
            report=company(settings,args.symbol[0],now,7)
            print(format_html_notice(Notice("assistant_reply","Công bố doanh nghiệp",now,"LOCAL",
                                            "\n".join(evaluation_lines(report)))))
            return 0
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
        elif args.task == "opportunity-preview":
            candidates = json.loads(args.input.read_text(encoding="utf-8-sig")) if args.input else watchlist_candidates(
                company(settings, entry.symbol, now, 7) for entry in entries if entry.enabled)
            weights = json.loads(args.weights.read_text(encoding="utf-8-sig")) if args.weights else None
            output = rank_opportunities(candidates, weights)
        elif args.task == "digest-preview":
            from ..providers.dnse_data import load_sessions

            as_of = args.as_of or now
            if as_of.utcoffset() is None or as_of > now:
                raise ValueError("DIGEST_AS_OF_INVALID")
            sessions = load_sessions(PROJECT_ROOT / "config/hose-sessions.csv")
            reports = [company(settings, entry.symbol, as_of, 7) for entry in entries if entry.enabled]
            notice, event_key = local_digest(args.slot, reports, sessions, as_of)
            output = {"event_key": event_key, "preview": format_html_notice(notice)}
        elif args.task=="market-preview":
            context=market_context(now)
            reports=[company(settings, entry.symbol, now, 7) for entry in entries if entry.enabled]
            by_symbol={row["symbol"]:row for row in reports}
            selected=[by_symbol[row["symbol"]] for row in research_priority(reports) if row["score"]][:3]
            lines=["Watchlist · "+str(len(reports))+" mã",
                   "Dữ kiện thị trường: độ phủ một phần", "Giá D1 và sức mạnh tương đối: chưa đủ dữ liệu",
                   *[f"{row['code']} · {row['value']} · {row['url']}" for row in context["rows"]
                     if row["status"] == "OFFICIAL_PERIOD_STATISTIC"]]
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
