"""Read-only dashboard queries and explicit Watchlist/backtest operations."""

from dataclasses import asdict
from datetime import datetime, timezone

from .analysis.daily import analyze_mock_d1
from .chart_cli import backtest_report, build, stock_report
from .charts import png_bytes
from .history import MARKET_TZ
from .market.monitor import overview_row
from .market.mock_quotes import quote_from_series
from .market.time_window import reporting_dates
from .notifications.formatter import GROUPS, format_html_notice, mock_market_notice, watchlist_notice
from .notifications.history import accepted_test, history_summary
from .providers.dnse_client import DnseError
from .providers.dnse_data import load_contract, load_sessions
from .simulation.mock_series import make_series, universe
from .simulation.storage import read_account, read_backtest
from .storage.watchlist import change_watchlist, list_watchlist


class Dashboard:
    def __init__(self, settings, *, sessions, contract, clock=None):
        self.settings = settings
        self.sessions = sessions
        self.contract = contract
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def watchlist(self):
        source, entries = list_watchlist(self.settings)
        return {"source": source, "entries": [asdict(entry) for entry in entries],
                "groups": GROUPS}

    def edit(self, body):
        action = body.get("action")
        if action not in {"add", "remove", "enable", "disable", "move"}:
            raise ValueError("Thao tác Watchlist không hợp lệ")
        if action == "remove" and body.get("confirmed") is not True:
            raise ValueError("Cần xác nhận xóa khỏi Watchlist")
        symbol, exchange, group = (body.get(key) for key in ("symbol", "exchange", "group"))
        if not isinstance(symbol, str) or any(value is not None and not isinstance(value, str)
                                             for value in (exchange, group)):
            raise ValueError("Trường Watchlist không hợp lệ")
        change_watchlist(self.settings, action, symbol, exchange, group)
        return self.watchlist()

    def chart_args(self, query, kind):
        from argparse import Namespace

        symbol = query.get("symbol") or None
        if query.get("timeframe", "D1") != "D1":
            raise ValueError("TIMEFRAME_NOT_SUPPORTED: chỉ hỗ trợ D1")
        if kind == "stock" and not symbol:
            raise ValueError("Chọn mã đang theo dõi")
        now = self.as_of(query).astimezone(MARKET_TZ)
        days = int(query.get("days", self.settings.analysis_window_days))
        reporting_dates(now, days)
        return Namespace(kind=kind, symbol=symbol, days=days, as_of=now, sessions=self.sessions)

    def as_of(self, query):
        current = self.clock()
        if "as_of" not in query:
            return current
        requested = datetime.fromisoformat(query["as_of"])
        if requested.utcoffset() is None or requested > current:
            raise ValueError("as_of phải có múi giờ và không được ở tương lai")
        return requested

    def overview(self, query):
        now = self.as_of(query)
        days = int(query.get("days", self.settings.analysis_window_days))
        start, end = reporting_dates(now, days)
        source, entries = list_watchlist(self.settings)
        entries = [entry for entry in entries if entry.enabled]
        sessions = load_sessions(self.sessions)
        covered = min(sessions) <= end <= max(sessions)
        latest = max((day for day, (_, close) in sessions.items() if close <= now), default=None) if covered else None
        try:
            load_contract(self.contract, mode="buffered_window")
        except (OSError, ValueError, TypeError, AttributeError, DnseError):
            contract_status = "CONTRACT_BLOCKED"
        else:
            contract_status = "OFFLINE"
        if query.get("metadata_only") == "1":
            return now, start, end, latest, [], [], source, contract_status
        series, _ = make_series([{"symbol": entry.symbol, "exchange": entry.exchange} for entry in entries],
                                self.sessions, now) if covered else ([], [])
        by_symbol = {item.symbol: item for item in series}
        rows, signals = [], []
        for entry in entries:
            item = by_symbol.get(entry.symbol) if entry.exchange == "HOSE" else None
            quote = None
            if item is not None:
                analysis = analyze_mock_d1(
                    item.bars.values(), item.sessions, symbol=entry.symbol, exchange=entry.exchange,
                    as_of=now, window_days=days, history_lookback_sessions=self.settings.history_lookback_sessions,
                )
                if analysis["latest"] and latest:
                    quote = quote_from_series(item, now)
                for point in analysis["points"]:
                    if point["signal"]:
                        signals.append(point["signal"] | {"symbol": entry.symbol, "group": entry.group,
                                                           "source": "MOCK"})
            # A closed D1 candle remains current until another reference session closes.
            row = overview_row(entry, quote, now=now, mock=True,
                               max_age=now - quote["timestamp"] if quote else None)
            if quote is None:
                row["reason"] = ("VENUE_CALENDAR_NOT_VERIFIED" if entry.exchange != "HOSE"
                                 else "CALENDAR_OUT_OF_RANGE" if not covered else "NO_DATA")
            rows.append(row)
        return now, start, end, latest, rows, signals, source, contract_status

    def previews(self, query):
        now, start, end, latest, rows, _, source, _ = self.overview(query)
        _, entries = list_watchlist(self.settings)
        history = self.settings.database.with_suffix(".telegram.sqlite3")
        counts = history_summary(history)
        return {
            "watchlist": format_html_notice(watchlist_notice(entries, source, now, trading_enabled=False)),
            "market": format_html_notice(mock_market_notice(rows, now, window=(start, end), latest_session=latest)),
            "history": counts, "accepted_test": accepted_test(history),
            "config_status": "Cấu hình hiện tại chưa được kiểm tra trong Dashboard",
        }

    def backtest(self, query, *, run=False):
        if run:
            args = self.chart_args(query, "backtest")
            source, instruments = universe(self.settings, args.symbol)
            start, _ = reporting_dates(args.as_of, args.days)
            return backtest_report(self.settings, self.sessions, args.as_of, start, source, instruments)
        try:
            report = read_backtest(self.settings.database.with_suffix(".simulation.sqlite3"))
        except ValueError as error:
            if str(error) in {"No simulation database found", "No backtest report found"}:
                return None
            raise
        return mock_report(report)

    def stock(self, query):
        args = self.chart_args(query, "stock")
        _, instruments = universe(self.settings, args.symbol)
        if len(instruments) != 1:
            raise ValueError("Mã có nhiều sàn trong Watchlist")
        if query.get("source") == "LIVE":
            from .live_data import live_stock

            return live_stock(self.settings, self.contract, args.symbol, instruments[0]["exchange"],
                              args.as_of, args.days, dashboard=True)
        if query.get("source", "MOCK") != "MOCK":
            raise ValueError("Nguồn dữ liệu không hợp lệ")
        return stock_report(self.settings, self.sessions, args.as_of, args.days, instruments[0])

    def paper(self, name):
        import re

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            raise ValueError("Tên tài khoản mô phỏng không hợp lệ")
        try:
            config, latest = read_account(self.settings.database.with_suffix(".simulation.sqlite3"), name)
        except ValueError as error:
            if str(error) in {"No simulation database found", "Paper account not found"}:
                return {"account": name, "status": "NO_DATA"}
            raise
        mock_report(config)
        return {"account": name, "configuration": config,
                "report": mock_report(latest[1]) if latest else None}

    def png(self, query):
        if query.get("source", "MOCK") != "MOCK":
            raise ValueError("CONTRACT_BLOCKED: quyền xuất PNG DNSE chưa được xác nhận")
        _, figure, _, _ = build(self.chart_args(query, "stock"), self.settings)
        return png_bytes(figure)

    def financial(self, query):
        from .reports.cli import company_view
        from .reports.financial import telegram_preview

        now = self.as_of(query)
        days = int(query.get("days", 7))
        if days not in (7, 14, 30):
            raise ValueError("Cửa sổ công bố hỗ trợ 7, 14 hoặc 30 ngày")
        view, entries = company_view(self.settings, query.get("symbol"), now, days,
                                     mock=query.get("mock") == "1", sessions=self.sessions)
        return view | {"telegram_preview": telegram_preview(entries, view, now)}

    def analyst(self, query):
        from .reports.analyst import answer, company, coverage_rows, evaluation_lines, research_priority
        from .notifications.formatter import Notice, format_html_notice

        now = self.as_of(query)
        days = int(query.get("days", 7))
        if days not in (7, 14, 30):
            raise ValueError("Cửa sổ tin hỗ trợ 7, 14 hoặc 30 ngày")
        if query.get("coverage") == "1":
            return {"rows":coverage_rows(self.settings,now,days)}
        if query.get("opportunity") == "1":
            from .reports.opportunity import rank_opportunities, watchlist_candidates

            _, entries = list_watchlist(self.settings)
            return rank_opportunities(watchlist_candidates(
                company(self.settings, entry.symbol, now, days) for entry in entries if entry.enabled
            ))
        if query.get("research") == "1":
            _, entries = list_watchlist(self.settings)
            return {"rows": research_priority([company(self.settings, entry.symbol, now, days)
                                               for entry in entries if entry.enabled])}
        view = company(self.settings, query.get("symbol"), now, days)
        if "question" in query:
            return answer(view, query["question"])
        return view | {"telegram_preview": format_html_notice(
            Notice("assistant_reply","Công bố doanh nghiệp",now,"LOCAL","\n".join(evaluation_lines(view))))}


def mock_report(report):
    if report.get("source") != "MOCK":
        raise ValueError("CONTRACT_BLOCKED")
    return report
