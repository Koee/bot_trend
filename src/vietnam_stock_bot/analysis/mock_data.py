"""Deterministic synthetic D1 scenarios on a supplied trading calendar."""

from dataclasses import replace

from ..history import DailyBar

SCENARIOS = (
    "up", "down", "sideways", "breakout", "false-breakout", "volume-spike",
    "missing", "stale", "invalid", "short-history",
)


def mock_bars(sessions, as_of, scenario: str, limit: int = 200) -> list[DailyBar]:
    if scenario not in SCENARIOS:
        raise ValueError("Unknown MOCK scenario")
    days = sorted(day for day, (_, close) in sessions.items() if close <= as_of)
    days = days[-limit:]
    if scenario == "short-history":
        days = days[-30:]
    bars = []
    for index, day in enumerate(days):
        opening, closing = sessions[day]
        price = 30_000
        if scenario in {"up", "breakout"}:
            price += index * 20
        elif scenario == "down":
            price -= index * 20
        bars.append(DailyBar(day, opening, closing, price, price + 50, price - 50, price, 1_000))

    if not bars:
        return bars
    last = bars[-1]
    if scenario == "up" and len(bars) > 1:
        return bars[:-1] + [replace(last, high_vnd=bars[-2].high_vnd)]
    if scenario == "breakout":
        return bars[:-1] + [replace(last, high_vnd=last.close_vnd + 600,
                                   close_vnd=last.close_vnd + 500, volume_shares=2_000)]
    if scenario == "false-breakout":
        return bars[:-1] + [replace(last, high_vnd=last.close_vnd + 500, volume_shares=2_000)]
    if scenario == "volume-spike":
        return bars[:-1] + [replace(last, volume_shares=4_000)]
    if scenario == "missing" and len(bars) > 2:
        return bars[:-2] + bars[-1:]
    if scenario == "stale":
        return bars[:-1]
    if scenario == "invalid":
        return bars[:-1] + [replace(last, volume_shares=-1)]
    return bars
