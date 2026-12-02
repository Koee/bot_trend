"""Vietnamese plain-text notifications for approved offline data."""

from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from math import isfinite

from ..history import MARKET_TZ

TITLES = {
    "assistant_reply": "Trợ lý cổ phiếu",
    "test": "Kiểm tra Telegram",
    "market_overview": "Tổng quan thị trường",
    "watchlist_summary": "Tóm tắt Watchlist",
    "technical_analysis": "Phân tích kỹ thuật",
    "BUY_SETUP": "Điều kiện theo dõi mua",
    "SELL_WARNING": "Cảnh báo bán",
    "breakout": "Cảnh báo phá vỡ",
    "volume": "Cảnh báo khối lượng",
    "risk": "Cảnh báo rủi ro",
    "financial_report": "Báo cáo tài chính",
    "ai_analysis": "Giải thích bằng AI",
    "system_health": "Trạng thái hệ thống",
    "daily_summary": "Báo cáo cuối phiên",
    "local_market_digest": "Bản tin thị trường theo dữ kiện đã đối chiếu",
    "data_quality": "Sức khỏe dữ liệu Watchlist",
    "provider_connection": "Trạng thái nguồn dữ liệu",
}

DELIVERABLE = {
    "test", "market_overview", "watchlist_summary", "system_health",
    "daily_summary", "data_quality", "provider_connection", "assistant_reply", "local_market_digest",
}


BRAND = {
    "assistant_reply": "BOT_TREND | Trợ lý cổ phiếu",
    "watchlist_summary": "📋 BOT_TREND | WATCHLIST",
    "market_overview": "📊 BOT_TREND | MARKET OVERVIEW",
    "daily_summary": "📊 BOT_TREND | MARKET OVERVIEW",
    "technical_analysis": "📈 BOT_TREND | TECHNICAL ANALYSIS",
    "ai_analysis": "📈 BOT_TREND | TECHNICAL ANALYSIS",
    "financial_report": "📄 BOT_TREND | FINANCIAL REPORT",
    "system_health": "🛡 BOT_TREND | SYSTEM STATUS",
    "data_quality": "🛡 BOT_TREND | SYSTEM STATUS",
    "provider_connection": "🛡 BOT_TREND | SYSTEM STATUS",
    "test": "🧪 BOT_TREND | TEST",
    **dict.fromkeys(("BUY_SETUP", "SELL_WARNING", "breakout", "volume", "risk"),
                    "🔔 BOT_TREND | SIGNAL ALERT"),
}
GROUPS = {
    "banking": "🏦 NGÂN HÀNG",
    "technology": "💻 CÔNG NGHỆ",
    "aviation": "✈️ HÀNG KHÔNG",
    "consumer": "🛒 TIÊU DÙNG",
    "retail": "🛍 BÁN LẺ",
    "automotive": "🏭 CÔNG NGHIỆP, Ô TÔ",
    "building_materials": "🏗 VẬT LIỆU XÂY DỰNG",
    "steel": "🔩 THÉP",
    "conglomerate": "🏢 TẬP ĐOÀN ĐA NGÀNH",
    "real_estate": "🏙 BẤT ĐỘNG SẢN",
    "securities": "📈 CHỨNG KHOÁN",
    "other": "NHÓM KHÁC",
}
SEPARATOR = "━━━━━━━━━━━━━━━━━"
MESSAGE_LIMIT = 4096
TRUNCATED = "… Đã lược bớt do giới hạn tin nhắn."
Line = tuple[str, bool]


@dataclass(frozen=True)
class Layout:
    intro: tuple[Line, ...]
    sections: tuple[Line, ...]
    footer: tuple[Line, ...]


@dataclass(frozen=True)
class Notice:
    kind: str
    source: str
    observed_at: datetime
    data_status: str
    content: str
    symbol: str | None = None
    reason: str | None = None
    layout: Layout | None = None
    layout_test: bool = False


def format_notice(notice: Notice) -> str:
    if notice.observed_at.utcoffset() is None:
        raise ValueError("Notification timestamp requires a timezone")
    stamp = notice.observed_at.astimezone(MARKET_TZ).strftime("%Y-%m-%d %H:%M:%S %z")
    fields = [
        TITLES.get(notice.kind, notice.kind),
        f"Nguồn — {notice.source}",
        f"Thời điểm — {stamp}",
        f"Trạng thái — {notice.data_status}",
    ]
    if notice.symbol:
        fields.append(f"Mã — {notice.symbol}")
    fields.append(notice.content)
    if notice.reason:
        fields.append(f"Lý do — {notice.reason}")
    return "\n".join(fields)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _limit_line(text: str, limit: int) -> str:
    if _units(text) <= limit:
        return text
    return text.encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def format_html_notice(notice: Notice) -> str:
    if notice.observed_at.utcoffset() is None:
        raise ValueError("Notification timestamp requires a timezone")
    local = notice.observed_at.astimezone(MARKET_TZ)
    title = BRAND.get(notice.kind, "BOT_TREND | THÔNG BÁO")
    header = [(title, True), ("", False), (local.strftime("🕒 %H:%M · %d/%m/%Y"), False)]
    if notice.layout_test:
        header.append(("🧪 TEST — Bản xem thử giao diện", True))
    header.append((SEPARATOR, False))
    if notice.layout is not None:
        header.extend(notice.layout.intro)
        body = list(notice.layout.sections)
        footer = list(notice.layout.footer)
    else:
        body = [(TITLES.get(notice.kind, notice.kind), True)]
        if notice.symbol:
            body.append((f"Mã — {notice.symbol}", True))
        body.extend((line, False) for line in notice.content.splitlines())
        if notice.reason:
            body.append((f"Lý do — {notice.reason}", False))
        footer = [(f"📡 Nguồn: {notice.source}", False), (f"Trạng thái: {notice.data_status}", False)]
    footer = [(SEPARATOR, False), *footer]
    # Count decoded text before escaping to avoid cutting a tag or entity.
    header = [(_limit_line(text, 256), bold) for text, bold in header]
    footer = [(_limit_line(text, 256), bold) for text, bold in footer]
    budget = MESSAGE_LIMIT - sum(_units(text) + 1 for text, _ in header + footer) + 1
    if sum(_units(text) + 1 for text, _ in body) > budget:
        remaining = budget - _units(TRUNCATED) - 1
        kept = []
        for text, bold in body:
            if remaining <= 0:
                break
            if _units(text) + 1 > remaining:
                if remaining > 1:
                    kept.append((_limit_line(text, remaining - 1), bold))
                break
            kept.append((text, bold))
            remaining -= _units(text) + 1
        body = [*kept, (TRUNCATED, False)]

    lines = []
    for text, bold in header + body + footer:
        safe = escape(text, quote=False)
        lines.append(f"<b>{safe}</b>" if bold else safe)
    return "\n".join(lines)


def _grouped(pairs):
    buckets = {}
    for group, value in pairs:
        buckets.setdefault(group, []).append(value)
    order = {key: index for index, key in enumerate(GROUPS)}
    for group in sorted(buckets, key=lambda key: (order.get(key, len(order)), key)):
        heading = GROUPS.get(group, group.replace("_", " ").upper())
        yield heading, buckets[group]


def watchlist_notice(entries, source: str, observed_at: datetime, *, trading_enabled: bool) -> Notice:
    enabled = [entry for entry in entries if entry.enabled]
    sections = []
    for heading, symbols in _grouped((entry.group, entry.symbol) for entry in enabled):
        symbols.sort()
        sections.append((f"{heading} ({len(symbols)})", True))
        sections.extend((" · ".join(symbols[i:i + 3]), False) for i in range(0, len(symbols), 3))
        sections.append(("", False))
    if not sections:
        sections.append(("Watchlist trống.", False))
    source_label = {"sqlite": "SQLite", "yaml": "YAML"}.get(source, source)
    footer = (
        (f"📌 Tổng số mã: {len(enabled)}", True),
        (f"📡 Nguồn: {source_label}", False),
        (f"🔒 Trading: {'ON' if trading_enabled else 'OFF'}", False),
    )
    return Notice("watchlist_summary", source.upper(), observed_at, "LOCAL", "",
                  layout=Layout((), tuple(sections), footer))


def _vnd(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def _percent(value: float) -> str:
    return f"{value:+.2f}%".replace(".", ",")


def mock_market_notice(
    rows: list[dict], observed_at: datetime, *,
    window: tuple[date, date] | None = None, latest_session: date | None = None,
) -> Notice:
    if any(
        row["data_mode"] != "MOCK" or row["provider"] != "MOCK"
        or row["data_status"] not in {"MOCK", "NO_DATA"}
        for row in rows
    ):
        raise ValueError("Market overview requires MOCK or missing fixture quotes")
    if window is not None:
        return _market_layout(rows, observed_at, window, latest_session)
    lines = []
    for row in rows[:30]:
        symbol = row["symbol"]
        if row["data_status"] == "NO_DATA":
            lines.append(f"{symbol} — NO_DATA")
        else:
            lines.append(
                f"{symbol} — {row['latest_price_vnd']:,} VND | "
                f"{row['change_percent']:+.2f}% | KL {row['volume_shares']:,}"
            )
    if len(rows) > 30:
        lines.append(f"Còn {len(rows) - 30} mã.")
    return Notice(
        "market_overview", "MOCK", observed_at, "MOCK",
        "Dữ liệu mô phỏng.\n" + ("\n".join(lines) or "Watchlist trống."),
    )


def _market_layout(rows, observed_at, window, latest_session):
    def has_price(row):
        price, change = row.get("latest_price_vnd"), row.get("change_percent")
        return (
            row["data_status"] == "MOCK" and type(price) is int and price > 0
            and type(change) in (float, int) and isfinite(change)
        )

    def day(value):
        return value.strftime("%d/%m/%Y") if value else "Chưa xác định"

    usable = [row for row in rows if has_price(row)]
    changes = [row["change_percent"] for row in usable]
    intro = (
        ("⚠️ Dữ liệu mô phỏng (MOCK)", True),
        (f"Khoảng báo cáo: {day(window[0])} – {day(window[1])}", False),
        (f"Phiên đã đóng gần nhất: {day(latest_session)}", False),
        (f"Watchlist: {len(rows)} mã", True),
        (f"🟢 Tăng {sum(change > 0 for change in changes)} · 🔴 Giảm {sum(change < 0 for change in changes)}"
         f" · ⚪ Đi ngang {sum(change == 0 for change in changes)}", False),
        (f"⚠️ Thiếu dữ liệu: {len(rows) - len(usable)} mã", False),
        ("", False),
    )
    notable = sorted(
        (row for row in usable if row["change_percent"] != 0),
        key=lambda row: (-abs(row["change_percent"]), row["symbol"]),
    )[:3]
    sections = [("Biến động đáng chú ý", True)]
    sections.append((" · ".join(
        f"{row['symbol']} {_percent(row['change_percent'])}" for row in notable
    ) or "Chưa có mã nổi bật.", False))
    for heading, items in _grouped((row.get("group") or "other", row) for row in rows):
        sections.extend([("", False), (f"{heading} ({len(items)})", True)])
        for row in sorted(items, key=lambda item: item["symbol"]):
            if not has_price(row):
                sections.append((f"⚠️ {row['symbol']} — Chưa có dữ liệu", False))
                continue
            change = row["change_percent"]
            icon = "🟢" if change > 0 else "🔴" if change < 0 else "⚪"
            sections.append((f"{icon} {row['symbol']} · {_vnd(row['latest_price_vnd'])} VND"
                             f" · {_percent(change)}", False))
    if not rows:
        sections.extend([("", False), ("Watchlist trống.", False)])
    footer = (("📡 Nguồn: MOCK", False), ("Trạng thái: MOCK · Trading: OFF", False))
    return Notice("market_overview", "MOCK", observed_at, "MOCK", "",
                  layout=Layout(intro, tuple(sections), footer))
