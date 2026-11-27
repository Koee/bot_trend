"""Validate and initialize the Phase 1 application."""

import argparse
import logging
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from .app_logging import Event, configure, log
from .credentials import CredentialConfigurationError, load_dnse_credentials
from .settings import PROJECT_ROOT, load_settings
from .storage.database import initialize
from .storage.watchlist import list_watchlist


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/application.toml")
    parser.add_argument(
        "--credentials-status", action="store_true",
        help="Check the configured DNSE credential source locally without showing keys",
    )
    args = parser.parse_args()
    if args.credentials_status:
        try:
            credentials = load_dnse_credentials()
        except CredentialConfigurationError as error:
            parser.exit(1, f"DNSE credentials: unavailable ({error})\n")
        print(f"DNSE credentials: configured (source: {credentials.source})")
        return 0
    configure()
    try:
        settings = load_settings(args.config)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        log(logging.ERROR, Event.CONFIG_FAILED)
        return 1

    configure(settings.log_level)
    log(logging.DEBUG, Event.STARTING)
    log(logging.INFO, Event.CONFIG_OK)
    try:
        initialize(settings)
        watchlist_source, watchlist = list_watchlist(settings)
    except sqlite3.Error:
        log(logging.ERROR, Event.DATABASE_FAILED)
        return 1
    if not any(entry.enabled for entry in watchlist):
        log(logging.WARNING, Event.EMPTY_WATCHLIST)
    log(logging.INFO, Event.DATABASE_OK)

    print(f"Timezone: {settings.timezone.key}")
    print(f"Watchlist: {len({entry.group for entry in watchlist})} groups, "
          f"{len(watchlist)} entries (source: {watchlist_source})")
    print("Database: ready")
    print("Trading: disabled")
    print("Providers: " + ", ".join(f"{name}=disabled" for name in settings.providers))
    print("Analysis, signals, reports, notifications: scaffold")
    print("Credentials: not required for startup")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
