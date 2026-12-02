"""Financial indicators and a citation-constrained explanation provider interface."""

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from ..history import MARKET_TZ
from ..market.time_window import reporting_dates
from ..notifications.formatter import Notice, format_html_notice

RATIOS = {
    "pretax_margin": ("pretax_profit", "revenue"),
    "net_margin": ("net_profit", "revenue"),
    "nim_period": ("net_interest_income", "avg_earning_assets"),
    "casa": ("demand_deposits", "deposits"),
    "npl": ("npl", "loans"),
    "llr": ("provision", "npl"),
    "credit_growth": ("loans", "prior_loans"),
    "roe_period": ("net_profit", "avg_equity"),
    "roa_period": ("net_profit", "avg_assets"),
}
COMMON = ("revenue", "net_profit", "operating_cash", "pretax_margin", "net_margin",
          "revenue_growth", "profit_growth")
SECTORS = {
    "banking": ("nim_period", "casa", "npl", "llr", "credit_growth", "roe_period", "roa_period"),
    "technology": ("technology_revenue", "segment_growth", "pretax_profit"),
    "steel": ("steel_output", "inventory"),
    "consumer": ("sales_volume", "pretax_profit"),
    "retail": ("store_revenue", "inventory", "same_store_growth"),
    "conglomerate": ("borrowings", "segment_profit"),
    "aviation": ("passengers", "cargo", "capacity"),
    "automotive": ("joint_venture_profit", "dividends"),
    "building_materials": ("materials_cost", "output_volume"),
}
REPORTED_BANKING = {
    "nim_period": "nim",
    "npl": "npl_ratio",
    "llr": "provision_coverage",
    "credit_growth": "credit_growth_reported",
    "roe_period": "roe",
    "roa_period": "roa",
}


class AnalysisProvider(Protocol):
    def prioritize(self, facts: tuple[dict, ...]) -> list[str]:
        """Return a list of existing fact IDs, without free text or numerical estimates."""


def report_view(documents, *, symbol, exchange, sector, as_of, days, technical=None,
                provider: AnalysisProvider | None = None, mock=False):
    start, end = reporting_dates(as_of, days)
    expected_mode = {"MOCK"} if mock else {"EXTRACTED", "UNVERIFIED"}
    documents = sorted(
        (doc for doc in documents if (doc["symbol"], doc["exchange"]) == (symbol, exchange)
         and doc["status"] in expected_mode and datetime.fromisoformat(doc["published_at"]) <= as_of),
        key=lambda doc: (doc["period_end"], doc["status"] in {"EXTRACTED", "MOCK"},
                         datetime.fromisoformat(doc["published_at"]),
                         datetime.fromisoformat(doc["retrieved_at"]), doc["hash"]), reverse=True,
    )
    recent = [doc for doc in documents if start <= datetime.fromisoformat(
        doc["published_at"]).astimezone(MARKET_TZ).date() <= end]
    financial = [doc for doc in documents if doc["kind"] in {"financial", "annual", "earnings"}]
    latest = {}
    for doc in financial:
        latest.setdefault((doc["kind"], doc["scope"], doc["period_start"], doc["period_end"]), doc)
    indicators = []
    for doc in latest.values():
        values = doc["metrics"]
        codes = (*COMMON, *SECTORS.get(sector, ()))
        if sector == "banking" and not mock:
            codes += ("credit_cost",)
        for code in codes:
            if code not in RATIOS:
                item = values.get(code)
            else:
                left, right = (values.get(key) for key in RATIOS[code])
                reported = values.get(REPORTED_BANKING.get(code, code))
                item = reported if reported and reported["unit"] == "%" else None
                if item is None and left and right and left["unit"] == right["unit"] == "VND" and Decimal(right["value"]) > 0:
                    ratio = Decimal(left["value"]) / Decimal(right["value"])
                    if code == "credit_growth":
                        ratio -= 1
                    item = {"value": str(round(100 * ratio, 2)), "unit": "%", "status": doc["status"],
                            "source": doc["url"], "locator": f"{left['locator']} + {right['locator']}"}
            indicators.append({"code": code, "period": doc["period_end"], "scope": doc["scope"],
                               "kind": doc["kind"], **(item or {"status": "INSUFFICIENT_DATA"})})
    # Free text from documents never reaches the provider. An external provider is disabled
    # until a future adapter has explicit approval to receive a particular data source.
    facts = tuple({"id": f"F{i}", "code": row["code"], "value": row["value"], "unit": row["unit"]}
                  for i, row in enumerate(indicators) if "value" in row)
    ordered = list(facts)
    if provider is not None and mock:
        by_id = {item["id"]: item for item in facts}
        picked = provider.prioritize(tuple(dict(item) for item in facts))
        if (not isinstance(picked, list) or any(type(key) is not str or key not in by_id for key in picked)
                or len(set(picked)) != len(picked)):
            raise ValueError("AI_OUTPUT_UNGROUNDED")
        ordered = [by_id[key] for key in picked]
    by_id = {f"F{i}": row for i, row in enumerate(indicators) if "value" in row}
    notes = [by_id[fact["id"]] for fact in ordered]
    changes = [fact for fact in notes
               if fact["code"] in {"revenue_growth", "profit_growth", "segment_growth", "credit_growth"}
               and fact["unit"] == "%"]
    technical_ref = None
    if (mock and technical and technical.get("source") == "MOCK" and technical.get("symbol") == symbol
            and technical.get("exchange") == exchange and technical.get("as_of")
            and datetime.fromisoformat(technical["as_of"]) <= as_of):
        technical_ref = {key: technical.get(key) for key in ("source", "status", "as_of", "rule_version", "latest_signal")}
        signal = technical_ref["latest_signal"]
        if signal and isinstance(signal["available_at"], datetime):
            technical_ref["latest_signal"] = signal | {"available_at": signal["available_at"].isoformat()}
    return {"symbol": symbol, "exchange": exchange, "sector": sector, "status": "MOCK" if mock and documents else
            "EXTRACTED" if any(doc["status"] == "EXTRACTED" for doc in documents) else
            "UNVERIFIED" if documents else "NO_DATA", "as_of": as_of.isoformat(), "window": [str(start), str(end)],
            "financial": financial, "recent": recent, "indicators": indicators,
            "analysis": {"mode": "RULE_BASED", "facts": notes, "technical_reference": technical_ref,
                         "positive": [fact for fact in changes if Decimal(fact["value"]) > 0],
                         "negative": [fact for fact in changes if Decimal(fact["value"]) < 0],
                         "risks": ["Có chỉ tiêu thiếu dữ liệu hoặc chưa được xác minh."]
                         if any("value" not in item for item in indicators) else [],
                         "interpretation": "Chưa đủ căn cứ để quy kết biến động giá cho công bố doanh nghiệp."}}


def telegram_preview(entries, view, as_of):
    enabled = [entry.symbol for entry in entries if entry.enabled]
    lines = [f"Watchlist ({len(enabled)}): " + " · ".join(enabled),
             f"Cửa sổ thông tin: {' – '.join(view['window'])}",
             f"Công bố trong kỳ của {view['symbol']}: {len(view['recent'])}"]
    for doc in view["recent"][:5]:
        lines.extend([doc["title"], doc["url"]])
    if view["financial"]:
        doc = view["financial"][0]
        lines.extend([f"Kỳ mới nhất đã lưu: {doc['period_end']} · {doc['scope']}", doc["url"]])
        if doc.get("attribution"):
            lines.append(doc["attribution"])
    for fact in view["analysis"]["facts"][:3]:
        lines.append(f"{fact['code']}: {fact['value']} {fact['unit']} · {fact['period']}")
    for fact in (view["analysis"]["positive"] + view["analysis"]["negative"])[:2]:
        lines.append(f"Biến động chỉ tiêu: {fact['code']} {fact['value']}%")
    lines.append(view["analysis"]["interpretation"])
    return format_html_notice(Notice("financial_report", "IR doanh nghiệp / fixture", as_of, view["status"],
                                     "\n".join(lines), symbol=view["symbol"]))
