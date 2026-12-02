"""Windows launcher with a process lock and cooperative shutdown."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4
import webbrowser

from .dashboard import make_server
from .dashboard_data import Dashboard
from .settings import PROJECT_ROOT, load_settings
from .runtime_config import COMPONENTS, load_runtime
from .history import MARKET_TZ

BASE = PROJECT_ROOT / "reports/private/runtime"
URL = "http://127.0.0.1:8765"
CONTRACT = PROJECT_ROOT / "config/dnse-contract.toml"
SESSIONS = PROJECT_ROOT / "config/hose-sessions.csv"
MARKET_SCHEDULE = (("health", 8, 30), ("update", 15, 15), ("report", 15, 30))


class AlreadyRunning(ValueError):
    pass


@contextmanager
def app_lock(name):
    import msvcrt

    BASE.mkdir(parents=True, exist_ok=True)
    with (BASE / (name + ".lock")).open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise AlreadyRunning(f"{name} đang chạy") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def lock_name(component):
    return "managed-telegram-assistant" if component == "telegram-assistant" else component


def active(component="dashboard"):
    try:
        with app_lock(lock_name(component)):
            return False
    except AlreadyRunning:
        return True


def current(component="dashboard"):
    if not active(component):
        return None
    try:
        value = json.loads((BASE / (component + ".json")).read_text(encoding="utf-8"))
        if isinstance(value, dict) and type(value.get("pid")) is int and isinstance(value.get("generation"), str):
            return value
    except (FileNotFoundError, ValueError):
        return None


def _wait_until_stopped(should_stop, seconds):
    deadline = time.monotonic() + seconds
    while not should_stop() and time.monotonic() < deadline:
        time.sleep(.5)


def _market_blocker():
    from .market.workflow import provider_status

    health = provider_status(CONTRACT)
    return "CONTRACT_BLOCKED" if health == "CONTRACT_BLOCKED" else None


def _market_worker(settings, should_stop):
    from .market.state import CycleBusy
    from .market.workflow import run_cycle

    completed = set()
    day = None
    while not should_stop():
        now = datetime.now(MARKET_TZ)
        if now.date() != day:
            day = now.date()
            completed.clear()
        if _market_blocker():
            print("CONTRACT_BLOCKED", flush=True)
            return
        for action, hour, minute in MARKET_SCHEDULE:
            if should_stop():
                return
            if action in completed or (now.hour, now.minute) < (hour, minute):
                continue
            try:
                result = run_cycle(settings, CONTRACT, SESSIONS, action=action, scheduled=True, now=now)
            except CycleBusy:
                break
            completed.add(action)
            print(action, result["status"], result.get("detail", ""), flush=True)
        _wait_until_stopped(should_stop, 20)


def _news_worker(settings, should_stop):
    from .reports.analyst import collect_and_store
    from .storage.watchlist import list_watchlist

    while not should_stop():
        _, entries = list_watchlist(settings)
        started = datetime.now(timezone.utc)
        try:
            collected = collect_and_store(settings, entries, started, 7, should_stop=should_stop)
            documents = collected["documents"]
            failures = [doc["reason"] for doc in documents if doc["status"] == "FAILED"]
            failures.extend(collected["cooldown_errors"])
            added = sum(doc.get("inserted", False) and doc["status"] == "EXTRACTED" for doc in documents)
            state = "PARTIAL_ERROR" if failures and added else "COLLECTOR_ERROR" if failures else "NEW_DATA" if added else "NO_NEW_DATA"
            result = {"status": state, "checked": len(documents), "new": added, "errors": failures}
        except (ValueError, OSError, sqlite3.Error):
            result = {"status": "COLLECTOR_ERROR", "errors": ["LOCAL_COLLECTOR_ERROR"]}
        result.update(started_at=started.isoformat(), finished_at=datetime.now(timezone.utc).isoformat())
        temporary = BASE / "news-collector-status.tmp"
        temporary.write_text(json.dumps(result), encoding="utf-8")
        temporary.replace(BASE / "news-collector-status.json")
        print(json.dumps(result), flush=True)
        _wait_until_stopped(should_stop, 6 * 3600)


def run(component="dashboard"):
    with app_lock(lock_name(component)):
        state_path = BASE / (component + ".json")
        stop_path = BASE / (component + ".stop")
        state_path.unlink(missing_ok=True)
        stop_path.unlink(missing_ok=True)
        generation = uuid4().hex

        def ready():
            state = {"pid": os.getpid(), "generation": generation}
            if component == "dashboard":
                state["url"] = URL
            temporary = BASE / (generation + ".tmp")
            temporary.write_text(json.dumps(state), encoding="utf-8")
            temporary.replace(state_path)

        def should_stop():
            try:
                return stop_path.read_text(encoding="ascii").strip() == generation
            except FileNotFoundError:
                return False

        try:
            components = load_runtime()
            if component != "dashboard" and not components[component]:
                raise ValueError("COMPONENT_DISABLED")
            settings = load_settings()
            if component == "dashboard":
                app = Dashboard(settings, sessions=SESSIONS, contract=CONTRACT)
                with make_server(8765, app) as server:
                    ready()
                    print(f"Dashboard listening at {URL}", flush=True)
                    server.timeout = .4
                    while not should_stop():
                        server.handle_request()
            elif component == "telegram-assistant":
                from .notifications.assistant import run_assistant

                run_assistant(settings, should_stop=should_stop, on_ready=ready)
            elif component == "market-monitor":
                if _market_blocker():
                    raise ValueError("CONTRACT_BLOCKED")
                ready()
                _market_worker(settings, should_stop)
            elif component == "news-collector":
                ready()
                _news_worker(settings, should_stop)
        finally:
            state_path.unlink(missing_ok=True)
            stop_path.unlink(missing_ok=True)


def start(component="dashboard"):
    if current(component):
        return
    if not active(component):
        BASE.mkdir(parents=True, exist_ok=True)
        with (BASE / (component + ".log")).open("ab") as log:
            worker = subprocess.Popen([sys.executable, "-B", "-m", "vietnam_stock_bot.windows_app", "run", component],
                                      cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                      stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
                                      env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    else:
        worker = None
    for _ in range(40):
        if current(component):
            return
        if worker is not None and worker.poll() is not None and not active(component):
            break
        time.sleep(.2)
    raise ValueError(f"{component} chưa khởi động. Xem reports/private/runtime/{component}.log")


def stop(components):
    pending = set(components)
    for _ in range(350):
        for component in tuple(pending):
            if not active(component):
                pending.remove(component)
                continue
            state = current(component)
            if state:
                target = BASE / (component + ".stop")
                temporary = BASE / (component + ".stop.tmp")
                temporary.write_text(state["generation"], encoding="ascii")
                temporary.replace(target)
        if not pending:
            return
        time.sleep(.2)
    raise ValueError("Chưa dừng. Xem log của " + ", ".join(sorted(pending)))


def component_status(component, enabled):
    state = current(component)
    if state:
        return {"status": "RUNNING", "pid": state["pid"], **({"url": URL} if component == "dashboard" else {})}
    if active(component):
        return {"status": "STARTING"}
    if not enabled:
        return {"status": "DISABLED"}
    if component == "market-monitor" and _market_blocker():
        return {"status": "CONTRACT_BLOCKED"}
    return {"status": "STOPPED"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("run", "start", "stop", "restart", "status", "open"))
    parser.add_argument("component", choices=COMPONENTS, nargs="?")
    args = parser.parse_args()
    action = args.action
    selected = (args.component,) if args.component else tuple(COMPONENTS)
    try:
        if action == "run":
            run(args.component or "dashboard")
        else:
            with app_lock("launcher"):
                if action in {"stop", "restart"}:
                    stop(selected)
                if action == "stop":
                    return
                components = load_runtime()
                if action == "open":
                    if not components["dashboard"]:
                        raise ValueError("Dashboard bị tắt trong runtime.toml")
                    start("dashboard")
                    webbrowser.open(URL)
                    return
                errors = {}
                if action in {"start", "restart"}:
                    for component in selected:
                        if not components[component] or (component == "market-monitor" and _market_blocker()):
                            continue
                        try:
                            start(component)
                        except (ValueError, OSError):
                            errors[component] = {"status": "START_FAILED",
                                                 "log": f"reports/private/runtime/{component}.log"}
                print(json.dumps({component: errors[component] if component in errors
                                  else component_status(component, components[component])
                                  for component in selected}))
                if errors:
                    return 1
    except (ValueError, OSError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
