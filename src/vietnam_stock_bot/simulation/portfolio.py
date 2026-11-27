"""Long-only inventory, cash settlement and simulated executions."""

from dataclasses import asdict, dataclass
from datetime import datetime

from .config import Rules

BPS = 10_000


def _ceil_bps(amount: int, bps: int) -> int:
    return (amount * bps + BPS - 1) // BPS


@dataclass(frozen=True)
class Order:
    instrument: str
    venue: str
    side: str
    signaled_at: datetime
    due_session: int
    prior_volume: int
    reason: str


@dataclass
class Position:
    shares: int
    cost_basis_vnd: int
    sellable_session: int


class Portfolio:
    def __init__(self, rules: Rules):
        self.rules = rules
        self.cash = rules.initial_cash_vnd
        self.positions: dict[str, Position] = {}
        self.receivables: list[tuple[str, int, int]] = []
        self.realized = 0
        self.costs = 0

    def settle(self, venue: str, session: int) -> None:
        outstanding = []
        for market, due, amount in self.receivables:
            if market == venue and due <= session:
                self.cash += amount
            else:
                outstanding.append((market, due, amount))
        self.receivables = outstanding

    def snapshot(self, marks: dict[str, int]) -> dict:
        held = {
            key: asdict(position) | {
                "average_cost_vnd": position.cost_basis_vnd / position.shares,
                "mark_vnd": marks.get(key),
                "unrealized_pnl_vnd": (
                    position.shares * marks[key] - position.cost_basis_vnd if key in marks else None
                ),
            }
            for key, position in self.positions.items()
        }
        unsettled = sum(item[2] for item in self.receivables)
        marked = all(key in marks for key in held)
        value = sum(row["shares"] * marks[key] for key, row in held.items()) if marked else None
        return {
            "cash_vnd": self.cash, "unsettled_cash_vnd": unsettled, "positions": held,
            "receivables": [dict(venue=venue, due_session=due, amount_vnd=amount)
                            for venue, due, amount in self.receivables],
            "realized_pnl_vnd": self.realized,
            "unrealized_pnl_vnd": sum(row["unrealized_pnl_vnd"] for row in held.values()) if marked else None,
            "market_value_vnd": value,
            "equity_vnd": self.cash + unsettled + value if value is not None else None,
        }

    def execute(self, order: Order, *, session: int, at: datetime, opening: int | None,
                marks: dict[str, int]) -> tuple[dict | None, str | None]:
        if session != order.due_session or at <= order.signaled_at:
            return None, "ORDER_OUTSIDE_EXECUTION_SESSION"
        if type(opening) is not int or opening <= 0:
            return None, "OPEN_UNAVAILABLE_OR_SUSPENDED"
        r = self.rules
        capacity = order.prior_volume * r.participation_bps // (BPS * r.lot_size)
        position = self.positions.get(order.instrument)

        if order.side == "BUY":
            if position:
                return None, "POSITION_ALREADY_OPEN"
            price = opening + _ceil_bps(opening, r.slippage_bps)
            equity = self.snapshot(marks)["equity_vnd"]
            if equity is None:
                return None, "PORTFOLIO_MARK_MISSING"
            if self.cash < price * r.lot_size + _ceil_bps(price * r.lot_size, r.buy_fee_bps):
                return None, "INSUFFICIENT_CASH"
            budget = min(self.cash, equity * r.max_weight_bps // BPS)
            lot_gross = price * r.lot_size
            lots = min(capacity, budget * BPS // (lot_gross * (BPS + r.buy_fee_bps)))
            if not lots:
                return None, "LOT_WEIGHT_OR_LIQUIDITY_LIMIT"
            shares = lots * r.lot_size
            gross = price * shares
            fee, tax = _ceil_bps(gross, r.buy_fee_bps), 0
            self.cash -= gross + fee
            basis = gross + fee
            self.positions[order.instrument] = Position(shares, basis, session + r.settlement_sessions)
            pnl = None
        elif order.side == "SELL":
            if not position:
                return None, "NO_POSITION"
            if session < position.sellable_session:
                return None, "SHARES_UNSETTLED"
            shares = position.shares
            if shares > capacity * r.lot_size:
                return None, "INSUFFICIENT_LIQUIDITY"
            price = opening - _ceil_bps(opening, r.slippage_bps)
            if price <= 0:
                return None, "INVALID_EXECUTION_PRICE"
            gross = price * shares
            fee, tax = _ceil_bps(gross, r.sell_fee_bps), _ceil_bps(gross, r.sell_tax_bps)
            proceeds = gross - fee - tax
            if proceeds <= 0:
                return None, "INSUFFICIENT_NET_PROCEEDS"
            basis = position.cost_basis_vnd
            pnl = proceeds - basis
            self.realized += pnl
            self.receivables.append((order.venue, session + r.settlement_sessions, proceeds))
            del self.positions[order.instrument]
        else:
            raise ValueError("Unsupported simulated order side")

        slippage = abs(price - opening) * shares
        self.costs += fee + tax + slippage
        return {
            "instrument": order.instrument, "side": order.side, "executed_at": at.isoformat(),
            "shares": shares, "reference_open_vnd": opening, "fill_vnd": price, "fee_vnd": fee,
            "tax_vnd": tax, "slippage_vnd": slippage, "realized_pnl_vnd": pnl,
            "cost_basis_vnd": basis, "settlement_session": session + r.settlement_sessions,
        }, None
