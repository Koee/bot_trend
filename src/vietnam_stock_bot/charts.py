"""Render existing D1 analysis and replay results using a headless PNG canvas."""

from datetime import date, datetime
from io import BytesIO

from .history import MARKET_TZ

UP = "#087c60"
DOWN = "#c1364c"


def timestamp(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if stamp.utcoffset() is None:
        raise ValueError("Chart timestamps require a UTC offset")
    return stamp.astimezone(MARKET_TZ)


def display_time(value):
    return timestamp(value).strftime("%H:%M · %d/%m/%Y (UTC+7)")


def number(value, suffix="", decimals=0):
    if value is None:
        return "—"
    return f"{value:,.{decimals}f}".translate(str.maketrans(",.", ".,")) + suffix


def price_figure(report, points, signals, executions, title, start, as_of):
    from matplotlib.lines import Line2D
    from matplotlib.patches import Rectangle
    from matplotlib.ticker import FuncFormatter

    end = timestamp(as_of)
    if report.get("source") != "MOCK":
        raise ValueError("CONTRACT_BLOCKED")
    points = [point for point in points if point.get("status", "MOCK") == "MOCK"
              and timestamp(point["bar"]["closed_at"]) <= end]
    if not points:
        raise ValueError(report.get("reason") or "NO_DATA: không có nến D1 đã đóng")
    bars = [point["bar"] for point in points]
    days = [date.fromisoformat(str(bar["session_date"])) for bar in bars]
    if days != sorted(set(days)):
        raise ValueError("INVALID: thứ tự phiên hoặc phiên bị trùng")
    slots = {day: index for index, day in enumerate(days)}
    fig, (price, volume) = _figure(title, start, as_of, report.get("data_status", report.get("status")), (3, 1))
    price.tick_params(labelbottom=False)
    colors = [UP if bar["close_vnd"] >= bar["open_vnd"] else DOWN for bar in bars]
    for slot, (bar, color) in enumerate(zip(bars, colors, strict=True)):
        bottom, top = sorted((bar["open_vnd"], bar["close_vnd"]))
        price.vlines(slot, bar["low_vnd"], bar["high_vnd"], color=color, lw=1.1)
        if top == bottom:
            price.hlines(top, slot - .3, slot + .3, color=color, lw=1.5)
        else:
            price.add_patch(Rectangle((slot - .3, bottom), .6, top - bottom, facecolor=color))
    for key, name, color, style in (
        ("ema20", "EMA20", "#175cd3", "-"), ("ema50", "EMA50", "#9344a9", "-"),
        ("resistance20_vnd", "High20", "#9c6200", "--"), ("support20_vnd", "Low20", "#526174", "--"),
    ):
        values = [point.get(key) for point in points]
        if any(value is not None for value in values):
            price.plot(values, label=name, color=color, ls=style, lw=1.35)

    close_slots = {timestamp(bar["closed_at"]): i for i, bar in enumerate(bars)}
    event_labels = set()
    for signal in signals:
        kind = signal["kind"]
        slot = close_slots.get(timestamp(signal["available_at"]))
        if slot is not None and kind in {"BUY_SETUP", "SELL_WARNING"}:
            color, marker = (UP, "^") if kind == "BUY_SETUP" else (DOWN, "v")
            price.scatter(slot, bars[slot]["close_vnd"], marker=marker, color=color,
                          edgecolors="white", s=95, zorder=5, label=kind if kind not in event_labels else None)
            event_labels.add(kind)
    for execution in executions:
        stamp = timestamp(execution["executed_at"])
        slot = slots.get(stamp.date())
        if slot is None or not timestamp(bars[slot]["opened_at"]) <= stamp < timestamp(bars[slot]["closed_at"]):
            continue
        entry = execution["side"] == "BUY"
        label = "Vào mô phỏng" if entry else "Thoát mô phỏng"
        price.scatter(slot - .25, execution["fill_vnd"], marker="o" if entry else "s",
                      facecolors="white", edgecolors=UP if entry else DOWN, s=70, zorder=6,
                      label=label if label not in event_labels else None)
        event_labels.add(label)

    handles, _ = price.get_legend_handles_labels()
    handles.extend([Line2D([], [], color=UP, lw=4, label="Nến tăng/đi ngang"),
                    Line2D([], [], color=DOWN, lw=4, label="Nến giảm")])
    price.legend(handles=handles, loc="upper left", ncols=3, fontsize=8, framealpha=.93)
    price.margins(y=.22)
    price.set_ylabel("Giá (VND)")
    price.yaxis.set_major_formatter(FuncFormatter(lambda value, _: number(value)))
    volume.bar(range(len(bars)), [bar["volume_shares"] for bar in bars], width=.6, color=colors)
    average = [point.get("volume_ma20_shares") for point in points]
    if any(value is not None for value in average):
        volume.plot(average, color="#175cd3", lw=1.2, label="Volume MA20")
        volume.legend(loc="upper left", fontsize=8)
    volume.set_ylabel("Khối lượng (CP)")
    volume.yaxis.set_major_formatter(FuncFormatter(lambda value, _: number(value)))
    volume.set_xlim(-.7, len(bars) - .3)
    step = max(1, (len(days) + 5) // 6)
    volume.set_xticks(range(0, len(days), step), [day.strftime("%d/%m") for day in days[::step]])
    return fig


def backtest_figure(report):
    from matplotlib.dates import DateFormatter
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    if report.get("source") != "MOCK":
        raise ValueError("CONTRACT_BLOCKED")
    metrics = report["metrics"]
    equity = report["equity_curve"]
    drawdown = metrics["drawdown_curve"]
    if not any(row["equity_vnd"] is not None for row in equity) or report["data_status"] == "NO_DATA":
        raise ValueError("NO_DATA: không có chuỗi giá trị danh mục")
    window = report["analysis_window"]
    label = report["instruments"][0] if len(report["instruments"]) == 1 else f'{len(report["instruments"])} mã'
    fig, (upper, lower) = _figure(f"BACKTEST · {label}", window["start"], window["as_of"],
                                  report["data_status"], (2, 1))
    upper.plot([timestamp(row["at"]) for row in equity], [row["equity_vnd"] for row in equity],
               color="#175cd3", lw=2, label="Giá trị danh mục")
    lower.plot([timestamp(row["at"]) for row in drawdown], [row["drawdown_pct"] for row in drawdown],
               color=DOWN, lw=1.5, label="Drawdown")
    benchmark = report.get("benchmark_curve")
    if (isinstance(benchmark, list) and benchmark
            and [row.get("at") for row in benchmark] == [row["at"] for row in equity]):
        from math import isfinite

        values = [row.get("equity_vnd") for row in benchmark]
        if all(type(value) in (float, int) and isfinite(value) and value > 0 for value in values):
            upper.plot([timestamp(row["at"]) for row in benchmark], values,
                       ls="--", color="#526174", label="Benchmark")
    for axis, label, suffix, decimals in (
        (upper, "Danh mục (VND)", "", 0), (lower, "Drawdown (%)", "%", 2),
    ):
        axis.set_ylabel(label)
        axis.yaxis.set_major_locator(MaxNLocator(5))
        axis.yaxis.set_major_formatter(
            FuncFormatter(lambda value, _, suffix=suffix, decimals=decimals: number(value, suffix, decimals))
        )
        axis.legend(loc="upper left", fontsize=8)
    upper.tick_params(labelbottom=False)
    lower.xaxis.set_major_locator(MaxNLocator(5))
    lower.xaxis.set_major_formatter(DateFormatter("%d/%m", tz=MARKET_TZ))
    fig.subplots_adjust(bottom=.24)
    if excluded := report.get("excluded_instruments"):
        names = ", ".join(row["symbol"] for row in excluded[:5])
        extra = f" (+{len(excluded) - 5})" if len(excluded) > 5 else ""
        fig.text(.15, .81, f"Chưa có lịch sàn xác minh: {names}{extra}", size=9, color="#405371")
    items = [
        ("Vốn đầu kỳ", "initial_capital_vnd", " VND", 0), ("Vốn cuối kỳ", "final_equity_vnd", " VND", 0),
        ("Lợi suất", "total_return_pct", "%", 2), ("Drawdown tối đa", "max_drawdown_pct", "%", 2),
        ("Tỷ lệ thắng", "win_rate_pct", "%", 2), ("Profit Factor", "profit_factor", "", 2),
        ("Chi phí mô phỏng", "total_transaction_costs_vnd", " VND", 0),
    ]
    for index, (name, key, suffix, decimals) in enumerate(items):
        x, y = .15 + (index % 2) * .44, .17 - (index // 2) * .036
        fig.text(x, y, f"{name}  {number(metrics.get(key), suffix, decimals)}", size=9, color="#233450")
    return fig


def _figure(title, start, as_of, status, ratios):
    try:
        from matplotlib.figure import Figure
    except ModuleNotFoundError as error:
        raise ValueError("Cần Matplotlib trong .venv để tạo biểu đồ") from error

    day = timestamp(as_of).date()
    fig = Figure(figsize=(8, 7), dpi=160, facecolor="#f4f7fb")
    axes = fig.subplots(2, sharex=True, gridspec_kw={"height_ratios": ratios})
    fig.subplots_adjust(left=.15, right=.96, top=.77, bottom=.12, hspace=.16)
    fig.text(.15, .94, f"BOT_TREND  |  {title}", weight="bold", size=18, color="#142743")
    fig.text(.15, .895, f"{date.fromisoformat(str(start)):%d/%m/%Y} – {day:%d/%m/%Y}"
             f"   ·   Cập nhật {display_time(as_of)}", size=10, color="#405371")
    fig.text(.15, .85, f"MOCK  ·  Nguồn: fixture mô phỏng  ·  Trạng thái: {status}",
             weight="bold", size=11, color="#9c3d06")
    for axis in axes:
        axis.set_axisbelow(True)
        axis.grid(axis="y", color="#e3e9f2")
        axis.spines[["top", "right"]].set_visible(False)
        axis.tick_params(labelsize=9)
    axes[0].text(.5, .5, "MOCK", transform=axes[0].transAxes,
                 ha="center", va="center", weight="bold", size=42, color="#506284", alpha=.12)
    return fig, axes


def png_bytes(figure):
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    output = BytesIO()
    FigureCanvasAgg(figure).print_png(output)
    return output.getvalue()
