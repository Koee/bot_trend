"""Conservative point-in-time valuation using explicitly comparable facts."""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median


def valuation(facts, as_of, symbol):
    rows = [row for row in facts if row.get("symbol") == symbol and row.get("source") not in {None, "MOCK", "DNSE"}
            and row.get("status") == "VERIFIED" and row.get("reference")
            and (stamp := datetime.fromisoformat(row["available_at"])).utcoffset() is not None and stamp <= as_of]

    def pick(code):
        matching = [row for row in rows if row["code"] == code]
        return max(matching, key=lambda row: datetime.fromisoformat(row["available_at"]), default=None)

    def calculate(code, inputs, operation, compatible):
        selected = [pick(key) for key in inputs]
        if all(selected) and compatible(selected):
            try:
                values = [Decimal(item["value"]) for item in selected]
                value = operation(*values) if all(x.is_finite() for x in values) else None
            except (ArithmeticError, InvalidOperation):
                value = None
            if value is not None:
                return {"code": code, "value": str(round(value, 4)), "status": "VERIFIED_INPUTS",
                        "references": [item["reference"] for item in selected]}
        return {"code": code, "value": None, "status": "INSUFFICIENT_DATA"}

    def ratio(a, b):
        return a / b if b > 0 else None

    def aligned(items):
        a, b = items
        return (a.get("basis") and a.get("basis") == b.get("basis")
                and a.get("currency") == b.get("currency") == "VND"
                and as_of - datetime.fromisoformat(a["available_at"]) <= timedelta(days=7))

    def period(items):
        return (items[0].get("period") == items[1].get("period") and items[0].get("period")
                and items[0].get("scope") == items[1].get("scope") == "consolidated"
                and all(item.get("currency") == "VND" for item in items))

    eps = calculate("eps_ttm", ["earnings_ttm_common", "weighted_shares_ttm"],
                    ratio, lambda x: period(x) and all(row.get("period_type") == "TTM" for row in x))
    book = calculate("bvps", ["book_equity_common", "shares_outstanding"], ratio, period)
    for derived, numerator, denominator in (
        (eps, "earnings_ttm_common", "weighted_shares_ttm"),
        (book, "book_equity_common", "shares_outstanding"),
    ):
        if derived["value"] is None:
            explicit = pick(derived["code"])
            if explicit and explicit.get("currency") == "VND" and (
                derived["code"] != "eps_ttm" or explicit.get("period_type") == "TTM"
            ):
                derived.update(value=explicit["value"],status="VERIFIED_INPUTS",references=[explicit["reference"]])
            continue
        a, b = pick(numerator), pick(denominator)
        if a.get("basis") and a["basis"] == b.get("basis"):
            rows.append(a | {"code":derived["code"],"value":derived["value"],
                             "reference":" · ".join(derived["references"])})
    result = [eps, book,
              calculate("pe", ["price", "eps_ttm"], lambda a,b: ratio(a,b) if a > 0 else None,
                        lambda x: aligned(x) and x[1].get("period_type") == "TTM"),
              calculate("pb", ["price", "bvps"], lambda a,b: ratio(a,b) if a > 0 else None, aligned)]
    for code, a, b in (("roe","net_profit","average_equity"),("roa","net_profit","average_assets"),
                       ("net_margin","net_profit","revenue")):
        result.append(calculate(code, [a,b], lambda x,y: ratio(100*x,y), period))
    for code, key in (("revenue_growth","revenue"), ("profit_growth","net_profit")):
        result.append(calculate(code, [key,key+"_prior"], lambda x,y: ratio(100*(x-y),y),
                                lambda x: all(r.get("currency")=="VND" and r.get("scope")=="consolidated" for r in x)
                                and x[0].get("comparative_period") and x[0]["comparative_period"]==x[1].get("period")
                                and x[0].get("period_type") and x[0]["period_type"]==x[1].get("period_type")))
    for code in ("operating_cash", "borrowings"):
        row = pick(code)
        result.append({"code": code, "value": row["value"] if row else None,
                       "status":"VERIFIED_INPUTS" if row else "INSUFFICIENT_DATA",
                       "references":[row["reference"]] if row else []})
    # Comparison series must supply independently verified aggregates and provenance.
    for code in ("pe_1y", "pe_3y", "pe_5y", "pe_peer", "pe_market"):
        row = pick(code)
        value = None
        if row and row.get("coverage_complete") is True:
            values = [Decimal(str(item)) for item in row.get("values", [])]
            if values and all(item.is_finite() and item > 0 for item in values):
                value = str(round(median(values), 4))
        result.append({"code":code,"value":value,"status":"VERIFIED_INPUTS" if value else "INSUFFICIENT_DATA",
                       "references":[row["reference"]] if value else []})
    return {"status": "VALID" if any(row["code"]=="pe" and row["value"] is not None for row in result)
            else "INSUFFICIENT_DATA", "metrics":result}
