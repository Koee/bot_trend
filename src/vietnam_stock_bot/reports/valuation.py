"""Conservative point-in-time valuation using explicitly comparable facts."""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median


def fact_order(row):
    period_end = (row.get("period") or "").split("/")[-1]
    return period_end, row.get("document_kind") == "financial", datetime.fromisoformat(row["available_at"])


def price_reason(row, as_of):
    if not row:
        return "MISSING_MARKET_PRICE"
    observed = datetime.fromisoformat(row.get("observed_at") or row["available_at"])
    if observed.utcoffset() is None or observed > as_of:
        return "INCOMPATIBLE_BASIS"
    if as_of - observed > timedelta(days=7):
        return "STALE_MARKET_PRICE"
    return None


def valuation(facts, as_of, symbol):
    rows = [row for row in facts if row.get("symbol") == symbol and row.get("source") not in {None, "MOCK", "DNSE"}
            and row.get("status") == "VERIFIED" and row.get("reference") and row.get("scope") != "standalone"
            and (stamp := datetime.fromisoformat(row["available_at"])).utcoffset() is not None and stamp <= as_of]

    def pick(code):
        matching = [row for row in rows if row["code"] == code]
        return max(matching, key=fact_order, default=None)

    def calculate(code, inputs, operation, compatible):
        selected = [pick(key) for key in inputs]
        missing = [key for key, row in zip(inputs, selected) if not row]
        if inputs[0] == "price" and (reason := price_reason(selected[0], as_of)):
            return {"code":code, "value":None, "status":"INSUFFICIENT_DATA",
                    "reason":reason, "required":missing or inputs}
        if all(selected) and compatible(selected):
            try:
                values = [Decimal(item["value"]) for item in selected]
                value = operation(*values) if all(x.is_finite() for x in values) else None
            except (ArithmeticError, InvalidOperation):
                value = None
            if value is not None:
                return {"code": code, "value": str(round(value, 4)), "status": "VERIFIED_INPUTS",
                        "period": selected[0].get("period"), "period_type": selected[0].get("period_type"),
                        "references": [item["reference"] for item in selected]}
            return {"code": code, "value": None, "status": "INSUFFICIENT_DATA",
                    "reason": "INVALID_DENOMINATOR", "required": inputs}
        reason = ("INCOMPATIBLE_BASIS" if not missing else
                  "MISSING_MARKET_PRICE" if "price" in missing else
                  "MISSING_COMPARATIVE_PERIOD" if any(key.endswith("_prior") or key.startswith("average_") for key in missing)
                  or code == "eps_ttm" and bool(pick("eps_reported"))
                  else "MISSING_FIELDS")
        return {"code": code, "value": None, "status": "INSUFFICIENT_DATA", "reason": reason, "required": missing or inputs}

    def ratio(a, b):
        return a / b if b > 0 else None

    def aligned(items):
        a, b = items
        return (a.get("basis") and a.get("basis") == b.get("basis")
                and a.get("currency") == b.get("currency") == "VND")

    def period(items):
        return (items[0].get("period") == items[1].get("period") and items[0].get("period")
                and items[0].get("scope") == items[1].get("scope") == "consolidated"
                and items[0].get("currency") == "VND"
                and (items[1].get("currency") == "VND" or items[1].get("unit") == "shares")
                and items[0].get("period_type") == items[1].get("period_type")
                and (not any(item.get("basis") for item in items)
                     or items[0].get("basis") == items[1].get("basis")))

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
                derived.update(value=explicit["value"],status="VERIFIED_INPUTS",references=[explicit["reference"]],
                               period=explicit.get("period"),period_type=explicit.get("period_type"))
                derived.pop("reason", None)
                derived.pop("required", None)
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
                       ("net_margin","net_profit","revenue"), ("gross_margin","gross_profit","revenue")):
        item = calculate(code, [a,b], lambda x,y: ratio(100*x,y), period)
        supplied = pick(code)
        if supplied and supplied.get("unit") == "%" and (
            item["value"] is None or fact_order(supplied) > fact_order(pick(a))
        ):
            item = {"code":code,"value":supplied["value"],"status":"VERIFIED_INPUTS",
                    "period":supplied.get("period"), "period_type":supplied.get("period_type"),
                    "references":[supplied["reference"]]}
        result.append(item)
    for code, key in (("revenue_growth","revenue"), ("profit_growth","net_profit")):
        result.append(calculate(code, [key,key+"_prior"], lambda x,y: ratio(100*(x-y),y),
                                lambda x: all(r.get("currency")=="VND" and r.get("scope")=="consolidated" for r in x)
                                and x[0].get("comparative_period") and x[0]["comparative_period"]==x[1].get("period")
                                and x[0].get("period_type") and x[0]["period_type"]==x[1].get("period_type")
                                and x[0].get("basis")==x[1].get("basis")))
    for code in ("operating_cash", "borrowings"):
        row = pick(code)
        result.append({"code": code, "value": row["value"] if row else None,
                       "status":"VERIFIED_INPUTS" if row else "INSUFFICIENT_DATA",
                       "references":[row["reference"]] if row else [],
                       **({"period":row.get("period"),"period_type":row.get("period_type")} if row else
                          {"reason":"MISSING_FIELDS","required":[code]})})
    # Comparison series must supply independently verified aggregates and provenance.
    for code in ("pe_1y", "pe_3y", "pe_5y", "pe_peer", "pe_market"):
        row = pick(code)
        value = None
        reason = "MISSING_COMPARATIVE_PERIOD"
        if row and row.get("coverage_complete") is True:
            try:
                values = [Decimal(str(item)) for item in row.get("values", [])]
            except (InvalidOperation, TypeError):
                values = []
            if values and all(item.is_finite() and item > 0 for item in values):
                value = str(round(median(values), 4))
            else:
                reason = "INCOMPATIBLE_BASIS"
        result.append({"code":code,"value":value,"status":"VERIFIED_INPUTS" if value else "INSUFFICIENT_DATA",
                       "references":[row["reference"]] if value else [],
                       **({} if value else {"reason":reason,"required":[code]})})
    return {"status": "VALID" if any(row["code"] in {"pe", "pb"} and row["value"] is not None for row in result)
            else "INSUFFICIENT_DATA", "metrics":result}
