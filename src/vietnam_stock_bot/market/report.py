"""Build a daily Watchlist snapshot and a Vietnamese end-of-session report."""

from datetime import datetime

from ..history import MARKET_TZ
from ..notifications.formatter import Notice
from .monitor import DataStatus, overview_row

USABLE = {DataStatus.MOCK, DataStatus.VALID}


def snapshot_freshness(snapshot: dict) -> str:
    if snapshot["mode"] != "MOCK" and snapshot["system_status"] == "CONTRACT_BLOCKED":
        return DataStatus.CONTRACT_BLOCKED
    if snapshot["usable"]:
        if snapshot["issues"]:
            return DataStatus.INCOMPLETE
        return DataStatus.MOCK if snapshot["mode"] == "MOCK" else DataStatus.VALID
    states = {item["status"] for item in snapshot["issues"]}
    for status in (DataStatus.INVALID, DataStatus.STALE, DataStatus.PROVIDER_UNAVAILABLE):
        if status in states:
            return status
    return DataStatus.NO_DATA


def build_snapshot(entries, *, provider, mock, session_close, now, system_status):
    if not mock and system_status == "CONTRACT_BLOCKED":
        provider = None
    rows = []
    for entry in entries:
        if not entry.enabled:
            continue
        options = {
            "now": now, "mock": mock, "contract_ready": system_status != "CONTRACT_BLOCKED",
            "max_age": now - session_close,
        }
        try:
            quote = provider(entry.symbol, entry.exchange, session_close) if provider else None
            row = overview_row(entry, quote, provider_available=provider is not None, **options)
            if row["data_status"] not in USABLE:
                for field in ("latest_price_vnd", "previous_close_vnd", "change_vnd",
                              "change_percent", "volume_shares"):
                    row[field] = None
            value = quote.get("traded_value_vnd") if isinstance(quote, dict) else None
            row["traded_value_vnd"] = value if (
                row["data_status"] in USABLE and type(value) is int and value >= 0
            ) else None
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            row = overview_row(entry, None, provider_available=False, **options)
            row["traded_value_vnd"] = None
        rows.append(row)

    usable = [row for row in rows if row["data_status"] in USABLE]
    issues = [
        {"symbol": row["symbol"], "exchange": row["exchange"], "status": row["data_status"]}
        for row in rows if row["data_status"] not in USABLE
    ]
    complete = bool(rows) and len(usable) == len(rows)
    return {
        "mode": "MOCK" if mock else "OFFLINE", "system_status": system_status,
        "session": session_close.astimezone(MARKET_TZ).date().isoformat(), "observed_at": now.isoformat(),
        "tracked": len(rows), "usable": len(usable),
        "up": sum(row["change_vnd"] > 0 for row in usable),
        "down": sum(row["change_vnd"] < 0 for row in usable),
        "flat": sum(row["change_vnd"] == 0 for row in usable),
        "issues": issues, "rows": rows,
        "volume_shares": sum(row["volume_shares"] for row in usable) if complete else None,
        "traded_value_vnd": (
            sum(row["traded_value_vnd"] for row in usable)
            if complete and all(row["traded_value_vnd"] is not None for row in usable) else None
        ),
        "notable": sorted(usable, key=lambda row: (-abs(row["change_percent"]), row["symbol"]))[:3],
    }


def daily_notice(snapshot: dict) -> Notice:
    issue_rows = snapshot["issues"]
    details = ", ".join(f"{item['symbol']} ({item['status']})" for item in issue_rows[:15]) or "Không có"
    if len(issue_rows) > 15:
        details += f" (+{len(issue_rows) - 15} mã)"
    volume = snapshot["volume_shares"]
    traded_value = snapshot["traded_value_vnd"]
    notable = ", ".join(
        f"{row['symbol']} {row['change_percent']:+.2f}%" for row in snapshot["notable"]
    ) or "Không có"
    body = [
        f"Phiên — {snapshot['session']}",
        f"Watchlist — {snapshot['tracked']} mã, {snapshot['usable']} có dữ liệu dùng được",
        f"Tăng {snapshot['up']} | Giảm {snapshot['down']} | Đi ngang {snapshot['flat']}",
        f"Mã thiếu hoặc lỗi — {details}",
        "Khối lượng Watchlist — " + (f"{volume:,} cp" if volume is not None else "Chưa đủ dữ liệu"),
        "Giá trị giao dịch Watchlist — " + (
            f"{traded_value:,} VND" if traded_value is not None else "Chưa đủ dữ liệu"
        ),
        f"Biến động đáng chú ý — {notable}",
        f"Hệ thống — {snapshot['system_status']}; trading TẮT",
    ]
    if snapshot["mode"] == "MOCK":
        body.insert(1, "MOCK — Dữ liệu mô phỏng.")
    window = snapshot.get("time_window")
    if window is not None:
        latest = window["latest_available_provider_timestamp"] or "Chưa có"
        retrieved = window["data_retrieval_timestamp"] or "Chưa có"
        body[1:1] = [
            f"Khoảng báo cáo ({window['analysis_window_days']} ngày lịch) — "
            f"{window['analysis_start_date']} đến {window['analysis_end_date']}",
            f"Phiên đã đóng gần nhất — {window['latest_closed_session']}",
            f"Mốc nguồn DNSE — {latest} | Truy xuất DNSE — {retrieved}",
            f"Độ mới/độ phủ — {window['data_freshness']}",
            f"Phân tích chuỗi phiên — {window['history_status']}",
        ]
        if snapshot["mode"] == "MOCK":
            body.insert(1, f"Ảnh chụp mô phỏng — {window['observation_timestamp']}")
    for row in snapshot["rows"][:20]:
        name = row["symbol"]
        if row["data_status"] in USABLE:
            body.append(
                f"{name} — {row['latest_price_vnd']:,} VND | {row['change_vnd']:+,} VND "
                f"({row['change_percent']:+.2f}%) | KL {row['volume_shares']:,}"
            )
        else:
            body.append(f"{name} — {row['data_status']}")
    if len(snapshot["rows"]) > 20:
        body.append(f"Còn {len(snapshot['rows']) - 20} mã trong ảnh chụp.")
    mock = snapshot["mode"] == "MOCK"
    return Notice(
        "daily_summary", "MOCK" if mock else "LOCAL",
        datetime.fromisoformat(window["current_datetime"] if window else snapshot["observed_at"]),
        "MOCK" if mock else snapshot["system_status"],
        "\n".join(body),
    )
