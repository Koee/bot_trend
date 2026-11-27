"""Reporting windows in Vietnam calendar days."""

from datetime import datetime, timedelta

from ..history import MARKET_TZ


def reporting_dates(as_of: datetime, days: int):
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a UTC offset")
    if days not in (7, 14, 30, 90):
        raise ValueError("Reporting window must be 7, 14, 30 or 90 days")
    end = as_of.astimezone(MARKET_TZ).date()
    return end - timedelta(days=days - 1), end
