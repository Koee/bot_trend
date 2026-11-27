"""Central application logging with fixed messages and no credential fields."""

import logging
from enum import Enum


class Event(Enum):
    STARTING = "Checking application configuration"
    CONFIG_OK = "Application configuration validated"
    DATABASE_OK = "SQLite integrity check passed"
    EMPTY_WATCHLIST = "The configured watchlist is empty"
    CONFIG_FAILED = "Configuration invalid or unavailable"
    DATABASE_FAILED = "SQLite initialization or integrity check failed"


def configure(level: str = "INFO") -> None:
    logging.basicConfig(level=level, format="%(levelname)s %(name)s %(message)s", force=True)


def log(level: int, event: Event) -> None:
    logging.getLogger("vietnam_stock_bot").log(level, event.value)
