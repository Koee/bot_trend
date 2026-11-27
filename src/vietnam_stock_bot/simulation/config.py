"""Simulation assumptions. Values are illustrative and never broker fees."""

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

from ..settings import PROJECT_ROOT


@dataclass(frozen=True)
class Rules:
    initial_cash_vnd: int = 100_000_000
    lot_size: int = 100
    max_weight_bps: int = 2_000
    participation_bps: int = 1_000
    buy_fee_bps: int = 15
    sell_fee_bps: int = 15
    sell_tax_bps: int = 10
    slippage_bps: int = 10
    settlement_sessions: int = 2

    def __post_init__(self):
        if any(type(getattr(self, field.name)) is not int for field in fields(self)):
            raise ValueError("Simulation assumptions must be integers")
        if self.initial_cash_vnd < 1 or self.lot_size < 1 or self.settlement_sessions < 1:
            raise ValueError("Cash, lot size and settlement sessions must be positive")
        if not 0 < self.max_weight_bps <= 10_000 or not 0 < self.participation_bps <= 10_000:
            raise ValueError("Weight and participation must be between 1 and 10000 bps")
        if min(self.buy_fee_bps, self.sell_fee_bps, self.sell_tax_bps, self.slippage_bps) < 0:
            raise ValueError("Costs cannot be negative")
        if max(self.buy_fee_bps, self.sell_fee_bps + self.sell_tax_bps, self.slippage_bps) >= 10_000:
            raise ValueError("Fee, tax and slippage assumptions must be below 10000 bps")


def load_rules(path: Path = PROJECT_ROOT / "config/simulation.toml") -> Rules:
    with path.open("rb") as stream:
        values = tomllib.load(stream).get("simulation", {})
    return Rules(**values)
