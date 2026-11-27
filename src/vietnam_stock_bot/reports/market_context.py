"""Sourced market context with an explicit unpublished-data state."""
from datetime import date, datetime

from ..history import MARKET_TZ

HOSE = "https://www1.hsx.vn/vi/du-lieu-giao-dich/thong-ke/du-lieu-cuoi-ngay"
SBV = "https://www.sbv.gov.vn/documents/d/sbv_portal/527697"
NSO = "https://www.nso.gov.vn/bai-top/2026/11/bao-cao-tinh-hinh-kinh-te-xa-hoi-thang-muoi-va-10-thang-nam-2026/"


def market_context(as_of):
    local_day = as_of.astimezone(MARKET_TZ).date()
    rows = [{"code": code, "status": "NO_VERIFIED_CURRENT_VALUE", "url": source}
            for code, source in (
                ("VN-Index", HOSE), ("VN30", HOSE), ("Thanh khoản HOSE", HOSE),
                ("Độ rộng HOSE", HOSE), ("P/E thị trường", HOSE), ("Xu hướng ngành", HOSE),
                ("Khối ngoại", HOSE), ("Tỷ giá", SBV), ("Lãi suất", SBV),
            )]
    if local_day > date(2026, 11, 3):
        rows.append({"code": "CPI tháng 10/2026", "status": "OFFICIAL_PERIOD_STATISTIC",
                     "published_date": "2026-11-03", "period": "2026-10",
                     "value": "0,20% so với tháng trước; 5,09% so với cùng kỳ", "url": NSO})
    return {"as_of": as_of.isoformat(), "scope": "HOSE và vĩ mô Việt Nam", "status": "PARTIAL_COVERAGE",
            "relative_strength": "INSUFFICIENT_DATA", "rows": rows}
