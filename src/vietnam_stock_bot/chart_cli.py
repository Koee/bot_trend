"""Build and optionally deliver one chart from the existing offline pipelines."""

import argparse
import hashlib
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from .analysis.daily import analyze_mock_d1
from .charts import backtest_figure, display_time, number, png_bytes, price_figure, timestamp
from .market.time_window import reporting_dates
from .providers.dnse_client import DnseError
from .settings import PROJECT_ROOT, load_settings
from .signals.engine import RULE_VERSION
from .simulation.config import load_rules
from .simulation.mock_series import make_series, universe
from .simulation.replay import EXECUTION_VERSION
from .simulation_cli import _run

REASONS = {
    "CLOSE_BELOW_PRIOR_LOW20": "Đóng cửa dưới đáy 20 phiên trước",
    "CLOSE_ABOVE_PRIOR_HIGH20": "Đóng cửa trên đỉnh 20 phiên trước",
    "EMA_UP_TREND": "EMA xác nhận xu hướng tăng",
    "EMA_DOWN_TREND": "EMA cho thấy xu hướng giảm",
    "VOLUME_CONFIRMED": "Khối lượng xác nhận",
    "INTRADAY_BREAKOUT_REJECTED": "Đóng cửa không giữ được vùng phá vỡ",
    "VOLUME_NOT_CONFIRMED": "Khối lượng chưa xác nhận",
    "EMA_TREND_NOT_CONFIRMED": "EMA chưa xác nhận xu hướng",
    "HIGH_VOLUME_WITHOUT_PRICE_CONFIRMATION": "Khối lượng cao, giá chưa xác nhận",
    "NO_CONFIRMED_SETUP": "Chưa có điều kiện được xác nhận",
}


def add_options(parser, *, symbol_required=False):
    parser.add_argument("--mock", action="store_true", required=True, help="Chỉ dùng dữ liệu mô phỏng")
    parser.add_argument("--days", type=int, choices=(7, 14, 30, 90))
    parser.add_argument("--symbol", type=str.upper, required=symbol_required)
    parser.add_argument("--as-of", type=datetime.fromisoformat, help="ISO 8601 có UTC offset")
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    parser.add_argument("--sessions", type=Path, default=PROJECT_ROOT / "config/hose-sessions.csv")


def main(argv):
    parser = argparse.ArgumentParser(prog="python -m vietnam_stock_bot.cli chart")
    commands = parser.add_subparsers(dest="kind", required=True)
    for kind in ("stock", "backtest", "trade"):
        command = commands.add_parser(kind)
        add_options(command, symbol_required=kind != "backtest")
        command.add_argument("--output", type=Path, default=PROJECT_ROOT / "reports/charts",
                             help="Thư mục lưu PNG")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        report, figure, _, key = build(args, settings)
        image = png_bytes(figure)
        args.output.mkdir(parents=True, exist_ok=True)
        target = args.output / f"{args.kind}-{args.symbol or 'watchlist'}-{key[:12]}-mock.png"
        target.write_bytes(image)
        print(json.dumps({"path": str(target), "source": report["source"],
                          "excluded_instruments": report.get("excluded_instruments", [])}))
        return 0
    except ModuleNotFoundError:
        parser.exit(1, "Cần Matplotlib trong .venv để tạo biểu đồ. Xem README.\n")
    except (OSError, ValueError, sqlite3.Error, DnseError) as error:
        parser.exit(1, f"{error}\n")


def build(args, settings):
    as_of = timestamp(args.as_of or datetime.now(timezone.utc))
    days = args.days or settings.analysis_window_days
    start, _ = reporting_dates(as_of, days)
    watchlist_source, instruments = universe(settings, args.symbol)
    if args.symbol and len(instruments) != 1:
        raise ValueError("Symbol is ambiguous in the Watchlist")
    if args.symbol and instruments[0]["exchange"] != "HOSE":
        raise ValueError(f"{args.symbol}: NO_DATA / VENUE_CALENDAR_NOT_VERIFIED")

    summary = []
    if args.kind == "stock":
        instrument = instruments[0]
        report = stock_report(settings, args.sessions, as_of, days, instrument)
        points = report.get("points", [])
        signals = [point["signal"] for point in points if point["signal"]]
        title = f'{args.symbol} · {instrument["exchange"]} · D1'
        figure = price_figure(report, points, signals, [], title, start, as_of)
        latest = report["latest"]
        summary = [
            f'Đóng cửa: {number(latest["bar"]["close_vnd"], " VND")}',
            f'Phiên dữ liệu: {display_time(latest["bar"]["closed_at"])}',
            f'Dataset: {report["dataset_id"]}',
            f'Khối lượng: {number(latest["bar"]["volume_shares"], " CP")}',
            f'Biến động {days} ngày: {number((report["window_summary"] or {}).get("change_percent"), "%", 2)}',
            "Xu hướng: " + {"UP": "Tăng", "DOWN": "Giảm", "SIDEWAYS": "Đi ngang"}.get(latest["trend"], "Chưa xác định"),
        ]
        signal = report["latest_signal"]
        if signal:
            summary.append(f'{signal["kind"]}: ' + "; ".join(REASONS.get(reason, reason) for reason in signal["reasons"]))
        data_key = points
    else:
        report = backtest_report(settings, args.sessions, as_of, start, watchlist_source, instruments)
        title = f'BACKTEST · {args.symbol or "WATCHLIST"}'
        if args.kind == "trade":
            title = f'GIAO DỊCH MÔ PHỎNG · {args.symbol}'
            figure = price_figure(report, report["chart_points"], report["signal_events"],
                                  report["executions"], title, start, as_of)
        else:
            figure = backtest_figure(report)
        metrics = report["metrics"]
        summary = [
            f'Lợi suất mô phỏng: {number(metrics["total_return_pct"], "%", 2)}',
            f'Drawdown tối đa: {number(metrics["max_drawdown_pct"], "%", 2)}',
            f'Chi phí mô phỏng: {number(metrics["total_transaction_costs_vnd"], " VND")}',
        ]
        if excluded := report.get("excluded_instruments"):
            names = ", ".join(row["symbol"] for row in excluded[:5])
            summary.append(f"Chưa có lịch sàn xác minh: {names} ({len(excluded)} mã)")
        data_key = [report["chart_points"], report["executions"], metrics]
    status = report.get("data_status", report.get("status"))
    lines = [
        f"BOT_TREND | {title}", f"MOCK · Nguồn: fixture · Trạng thái: {status}",
        f"{start:%d/%m/%Y} – {as_of:%d/%m/%Y} · Cập nhật {display_time(as_of)}",
        *summary, "Kết quả mô phỏng. Không dùng để giao dịch.",
    ]
    # The visible caption is bounded before escaping. All values are text.
    plain = "\n".join(lines[1:])
    caption = f"<b>{escape(lines[0])}</b>\n{escape(plain)}"
    if len("\n".join(lines).encode("utf-16-le")) // 2 > 1024:
        raise ValueError("Caption dài hơn giới hạn Telegram")
    key = hashlib.sha256(json.dumps(
        [args.kind, args.symbol, report.get("exchange"), "D1", report["source"],
         report.get("dataset_id", report.get("datasets")), start, as_of.date(),
         report.get("excluded_instruments"), data_key],
        default=str, sort_keys=True,
    ).encode()).hexdigest()
    return report, figure, caption, key


def stock_report(settings, sessions_path, as_of, days, instrument):
    if instrument["exchange"] != "HOSE":
        return instrument | {"source": "MOCK", "timeframe": "D1", "dataset_id": None,
                             "status": "NO_DATA", "reason": "VENUE_CALENDAR_NOT_VERIFIED"}
    try:
        series, _ = make_series([instrument], sessions_path, as_of)
    except ValueError as error:
        if str(error) != "CALENDAR_OUT_OF_RANGE":
            raise
        return instrument | {"source": "MOCK", "timeframe": "D1", "dataset_id": None,
                             "status": "NO_DATA", "reason": "CALENDAR_OUT_OF_RANGE"}
    item = series[0]
    return analyze_mock_d1(item.bars.values(), item.sessions, **instrument, as_of=as_of,
                           window_days=days, history_lookback_sessions=settings.history_lookback_sessions
                           ) | {"dataset_id": item.dataset_id}


def backtest_report(settings, sessions_path, as_of, start, watchlist_source, instruments):
    return _run({
        "instruments": instruments, "start": start.isoformat(), "watchlist_source": watchlist_source,
        "rules": asdict(load_rules(PROJECT_ROOT / "config/simulation.toml")),
        "lookback": settings.history_lookback_sessions, "strategy_version": RULE_VERSION,
        "execution_version": EXECUTION_VERSION,
    }, sessions_path, as_of)
