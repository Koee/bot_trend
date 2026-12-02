"""Sourced market context with an explicit unpublished-data state."""
from datetime import date, datetime

from ..history import MARKET_TZ
from ..providers.dnse_client import DnseError
from ..providers.dnse_data import load_sessions
from ..settings import PROJECT_ROOT

HOSE = "https://www1.hsx.vn/vi/du-lieu-giao-dich/thong-ke/du-lieu-cuoi-ngay"
SBV = "https://www.sbv.gov.vn/documents/d/sbv_portal/527697"
NSO = "https://www.nso.gov.vn/du-lieu-va-so-lieu-thong-ke/2026/11/chi-so-gia-tieu-dung-chi-so-gia-vang-va-chi-so-gia-do-la-my-thang-muoi-va-muoi-thang-nam-2026/"
HOSE_REPORT = "https://web.stockbiz.vn/News/2026/11/27/1927930/hose-diem-tin-giao-dich-ngay-27-11-2026.aspx"
SESSION = date(2026, 11, 27)
SESSION_PUBLISHED = datetime(2026, 11, 27, 16, 34, 3, tzinfo=MARKET_TZ)
SESSION_VALUES = {
    "VN-Index": ("1.653,90 điểm (+1,49%)", "điểm"),
    "VN30": ("1.753,53 điểm (+1,43%)", "điểm"),
    "Thanh khoản HOSE": ("11.372 tỷ đồng, gồm 9.291 tỷ đồng khớp lệnh", "tỷ đồng"),
    "Khối ngoại": ("Mua ròng 562 tỷ đồng trên HOSE", "tỷ đồng"),
}


def market_context(as_of):
    local_day = as_of.astimezone(MARKET_TZ).date()
    rows = [{"code": code, "status": "NO_VERIFIED_CURRENT_VALUE", "url": source}
            for code, source in (
                ("VN-Index", HOSE), ("VN30", HOSE), ("Thanh khoản HOSE", HOSE),
                ("Độ rộng HOSE", HOSE), ("P/E thị trường", HOSE), ("Xu hướng ngành", HOSE),
                ("Khối ngoại", HOSE), ("Tỷ giá", SBV), ("Lãi suất", SBV),
            )]
    if as_of >= SESSION_PUBLISHED:
        try:
            sessions = load_sessions(PROJECT_ROOT / "config/hose-sessions.csv")
            latest = max((day for day, (_, close) in sessions.items() if close <= as_of), default=None)
            current = local_day <= max(sessions) and latest == SESSION
        except (OSError, DnseError, ValueError):
            current = False
        for row in rows:
            if row["code"] in SESSION_VALUES:
                value, unit = SESSION_VALUES[row["code"]]
                row.update(value=value, unit=unit, url=HOSE_REPORT, period=SESSION.isoformat(),
                           published_date=SESSION.isoformat(), available_at=SESSION_PUBLISHED.isoformat(),
                           source="Điểm tin HOSE đăng lại trên Stockbiz",
                           display_scope="LOCAL_DASHBOARD",
                           status="OFFICIAL_SESSION_SNAPSHOT" if current else "HISTORICAL_SESSION_SNAPSHOT")
    if local_day > date(2026, 11, 3):
        rows.append({"code": "CPI tháng 10/2026", "status": "OFFICIAL_PERIOD_STATISTIC",
                     "published_date": "2026-11-03", "period": "2026-10",
                     "value": "+0,20% so với tháng trước, +5,09% so với cùng kỳ", "unit": "%", "url": NSO})
        rows.append({"code": "Chỉ số giá đô la Mỹ tháng 10/2026", "status": "OFFICIAL_PERIOD_STATISTIC",
                     "published_date": "2026-11-03", "period": "2026-10",
                     "value": "−0,26% so với tháng trước, −1,26% so với cùng kỳ", "unit": "%", "url": NSO})
    return {"as_of": as_of.isoformat(), "scope": "HOSE và vĩ mô Việt Nam",
            "status": "PARTIAL_COVERAGE" if any("value" in row for row in rows) else "NO_DATA",
            "relative_strength": "INSUFFICIENT_DATA", "rows": rows}
