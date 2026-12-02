"""Replay MOCK session opens and closes through the existing D1 strategy."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime

from ..analysis.indicators import technical_points
from ..history import DailyBar, MARKET_TZ
from ..signals.engine import VOLUME_CONFIRMATION, evaluate, strategy_version
from .config import Rules
from .portfolio import Order, Portfolio

EXECUTION_VERSION = "simplified-d1-next-open-v1"


@dataclass(frozen=True)
class MockSeries:
    symbol: str
    exchange: str
    sessions: dict[date, tuple[datetime, datetime]]
    bars: dict[date, DailyBar]
    suspended_sessions: frozenset[date] = frozenset()
    dataset_id: str | None = None

    @property
    def key(self) -> str:
        return f"{self.exchange}:{self.symbol}"


def _valid_bar(bar: DailyBar, day: date, reference, closing: datetime) -> bool:
    try:
        bar.validate(day, day, closing)
    except (TypeError, ValueError, AttributeError):
        return False
    return (bar.opened_at, bar.closed_at) == reference


def _event(order: Order, status: str, **extra) -> dict:
    return asdict(order) | {
        "order_id": f"{order.instrument}:{order.signaled_at.isoformat()}:{order.side}",
        "signaled_at": order.signaled_at.isoformat(), "status": status,
    } | extra


def replay(
    series: list[MockSeries], rules: Rules, *, start: date, as_of: datetime,
    lookback: int = 200, volume_confirmation: float = VOLUME_CONFIRMATION,
) -> dict:
    if as_of.utcoffset() is None or start > as_of.astimezone(MARKET_TZ).date():
        raise ValueError("Invalid simulation start or as_of")
    if type(lookback) is not int or lookback < 50:
        raise ValueError("Simulation lookback must be at least 50 sessions")
    if any(type(item) is not MockSeries for item in series):
        raise ValueError("Simulation requires isolated MOCK series")
    if len({item.key for item in series}) != len(series):
        raise ValueError("Duplicate instrument series")
    version = strategy_version(volume_confirmation)
    calendars = {}
    events = defaultdict(list)
    for item in sorted(series, key=lambda candidate: candidate.key):
        if item.exchange in calendars and calendars[item.exchange] != item.sessions:
            raise ValueError("Mixed calendars for one exchange")
        calendars[item.exchange] = item.sessions
        for number, (day, (opening, closing)) in enumerate(sorted(item.sessions.items())):
            if opening <= as_of and day >= start:
                events[opening].append(("open", item, day, number))
            if closing <= as_of:
                events[closing].append(("close", item, day, number))

    portfolio = Portfolio(rules)
    history = defaultdict(list)
    marks = {}
    pending = {}
    opening_marks = {}
    benchmark_opens = {}
    benchmark_closes = {}
    benchmark_invalid = set()
    seen_closes = set()
    orders, executions, signals, chart, equity = [], [], [], [], []

    for at, batch in sorted(events.items()):
        openings = [event for event in batch if event[0] == "open"]
        for _, item, day, number in openings:
            portfolio.settle(item.exchange, number)
            bar = item.bars.get(day)
            value = (
                bar.open_vnd if day not in item.suspended_sessions and bar is not None and bar.opened_at == at
                else None
            )
            opening_marks[item.key] = value if type(value) is int and value > 0 else None
            benchmark_opens.setdefault(item.key, opening_marks[item.key])
            if item.key in portfolio.positions:
                marks.pop(item.key, None)
                if opening_marks[item.key] is not None:
                    marks[item.key] = opening_marks[item.key]

        # If several venues open together, execute exits first, then buys by instrument key.
        for _, item, _, number in sorted(
            openings, key=lambda event: (
                pending.get(event[1].key) is None or pending[event[1].key].side != "SELL",
                event[1].key,
            ),
        ):
            order = pending.pop(item.key, None)
            if order is None:
                continue
            opening = opening_marks[item.key]
            fill, reason = portfolio.execute(order, session=number, at=at, opening=opening, marks=marks)
            event = _event(order, "FILLED" if fill else "REJECTED", attempted_at=at.isoformat(), error=reason)
            orders.append(event)
            if fill is not None:
                executions.append(fill | {"order_id": event["order_id"]})
                marks[item.key] = opening

        recorded_close = False
        for kind, item, day, number in batch:
            if kind != "close":
                continue
            bar = item.bars.get(day)
            suspended = day in item.suspended_sessions
            valid = not suspended and bar is not None and _valid_bar(bar, day, item.sessions[day], at)
            trailing = history[item.key]
            if not valid:
                trailing.clear()
                marks.pop(item.key, None)
                if day >= start:
                    benchmark_invalid.add(item.key)
                    status = "SUSPENDED" if suspended else "NO_DATA" if bar is None else "INVALID"
                    chart.append({"instrument": item.key, "session": day.isoformat(), "status": status})
                    recorded_close = True
                continue

            trailing.append(bar)
            if len(trailing) > lookback:
                trailing.pop(0)
            marks[item.key] = bar.close_vnd
            if day < start:
                continue
            recorded_close = True
            seen_closes.add(item.key)
            benchmark_closes[item.key] = bar.close_vnd
            point = technical_points(trailing, include_extended=False)[-1]
            signal = evaluate(point, volume_confirmation=volume_confirmation)
            chart.append({"instrument": item.key, "session": day.isoformat(), "status": "MOCK",
                          **_chart_point(point)})
            if signal is None:
                continue
            if signal.rule_version != version:
                raise ValueError("Signal strategy version does not match the replay version")
            signals.append({"instrument": item.key, **asdict(signal),
                            "available_at": signal.available_at.isoformat()})
            held = item.key in portfolio.positions
            if not held and signal.kind == "BUY_SETUP":
                side, reason = "BUY", "BUY_SETUP"
            elif held and signal.kind == "SELL_WARNING" and "CLOSE_BELOW_PRIOR_LOW20" in signal.reasons:
                side, reason = "SELL", "CLOSE_BELOW_PRIOR_LOW20"
            else:
                continue
            pending[item.key] = Order(item.key, item.exchange, side, at, number + 1, bar.volume_shares, reason)

        if recorded_close or openings:
            snapshot = portfolio.snapshot(marks)
            equity.append({"at": at.isoformat(), **{
                key: snapshot[key] for key in (
                    "equity_vnd", "cash_vnd", "unsettled_cash_vnd", "realized_pnl_vnd", "unrealized_pnl_vnd",
                )
            }})

    final = portfolio.snapshot(marks)
    benchmark = None
    if series and not benchmark_invalid and all(
        item.key in seen_closes and benchmark_opens.get(item.key) for item in series
    ):
        benchmark = (
            sum(benchmark_closes[item.key] / benchmark_opens[item.key] for item in series) / len(series) - 1
        ) * 100
    return {
        "source": "MOCK", "data_status": (
            "NO_DATA" if not seen_closes else "INCOMPLETE"
            if benchmark_invalid or len(seen_closes) != len(series) else "MOCK"
        ),
        "model": "simplified simulation", "strategy_version": version,
        "volume_confirmation": volume_confirmation,
        "execution_version": EXECUTION_VERSION, "rules": asdict(rules),
        "analysis_window": {"start": start.isoformat(), "as_of": as_of.isoformat(), "lookback_sessions": lookback},
        "instruments": [item.key for item in series],
        "datasets": {item.key: item.dataset_id for item in series},
        "portfolio": final, "orders": orders, "executions": executions,
        "open_orders": [_event(order, "PENDING") for order in pending.values()],
        "closed_positions": [fill for fill in executions if fill["side"] == "SELL"],
        "signal_events": signals, "chart_points": chart, "equity_curve": equity,
        "metrics": metrics(rules.initial_cash_vnd, final["equity_vnd"], executions, equity,
                           portfolio.costs, benchmark, bool(seen_closes)),
    }


def _chart_point(point) -> dict:
    data = asdict(point)
    candle = data["bar"]
    for name in ("session_date", "opened_at", "closed_at"):
        candle[name] = candle[name].isoformat()
    return data


def metrics(initial, final, fills, curve, costs, benchmark, has_data=True) -> dict:
    closed = [fill["realized_pnl_vnd"] for fill in fills if fill["side"] == "SELL"]
    wins = [pnl for pnl in closed if pnl > 0]
    losses = [pnl for pnl in closed if pnl < 0]
    peak = initial
    drawdowns = []
    for point in curve:
        equity = point["equity_vnd"]
        if equity is None:
            drawdowns.append({"at": point["at"], "drawdown_pct": None})
        else:
            peak = max(peak, equity)
            drawdowns.append({"at": point["at"], "drawdown_pct": 100 * (peak - equity) / peak})
    values = [row["drawdown_pct"] for row in drawdowns]
    return {
        "initial_capital_vnd": initial, "final_equity_vnd": final if has_data else None,
        "total_return_pct": 100 * (final - initial) / initial if has_data and final is not None else None,
        "max_drawdown_pct": max(values) if has_data and values and None not in values else None,
        "win_rate_pct": 100 * len(wins) / len(closed) if closed else None,
        "profit_factor": sum(wins) / -sum(losses) if losses else None,
        "number_of_trades": len(closed), "execution_count": len(fills),
        "average_win_vnd": sum(wins) / len(wins) if wins else None,
        "average_loss_vnd": sum(losses) / len(losses) if losses else None,
        "total_transaction_costs_vnd": costs, "buy_and_hold_return_pct": benchmark,
        "drawdown_curve": drawdowns,
    }
