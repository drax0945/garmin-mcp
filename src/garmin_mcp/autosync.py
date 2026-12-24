"""Keep the local cache current without anyone running `sync`.

While the MCP server runs (that is, while Claude Desktop or Claude Code is open), a
background thread syncs every GARMIN_MCP_SYNC_MINUTES (default 15):

1. a quick incremental sync of recent days, so today's data is there first;
2. then a backfill of older history, back to the oldest activity on the account, in
   time-boxed slices so recent data keeps refreshing while years of history load.

Both save progress after every chunk, so quitting Claude or hitting Garmin's rate limit
loses nothing; the next run picks up where this one stopped. A file lock makes sure only
one process syncs at a time when both Claude apps run the server.

Nothing here prints to stdout: that is the MCP protocol channel. Logs go to stderr.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import db
from .config import get_settings

DEFAULT_INTERVAL_MIN = 15
BACKFILL_SLICE_S = 10 * 60  # backfill per run before handing back to a fresh incremental sync
CONTINUE_AFTER_S = 60  # pause between slices while history is still loading
MAX_BACKOFF_MIN = 240
HISTORY_RECHECK = timedelta(days=7)  # look for newly imported old activities once a week


def interval_minutes() -> int:
    """0 turns auto-sync off."""
    try:
        return max(0, int(os.getenv("GARMIN_MCP_SYNC_MINUTES", DEFAULT_INTERVAL_MIN)))
    except ValueError:
        return DEFAULT_INTERVAL_MIN


def _log(msg: str) -> None:
    print(f"[garmin-mcp auto-sync] {msg}", file=sys.stderr, flush=True)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- one syncer at a time


def _lock_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".sync.lock")


@contextmanager
def sync_lock(db_path: Path, wait: bool = False) -> Iterator[bool]:
    """Yield True if this process got the sync lock (an OS file lock, released on exit or crash)."""
    try:
        import fcntl
    except ImportError:  # not POSIX: no cross-process lock, sync anyway
        yield True
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(db_path), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def sync_in_progress(db_path: Path) -> bool:
    if WORKER and WORKER.running:
        return True
    with sync_lock(db_path) as got:
        return not got


# ---------------------------------------------------------------- one run


def ensure_history_start(client: Any, conn: Any, *, force: bool = False) -> date:
    """Start of the account's history (oldest activity), cached and re-checked weekly."""
    from .sync import DEFAULT_FIRST_SYNC_DAYS, history_start

    cached, checked = db.get_meta(conn, "history_start"), db.get_meta(conn, "history_start_checked")
    fresh = checked and datetime.fromisoformat(checked) > datetime.now(UTC) - HISTORY_RECHECK
    if cached and fresh and not force:
        return date.fromisoformat(cached)
    found = history_start(client)
    if found is None:  # no activities: keep what we have, or the default first-sync window
        found = date.fromisoformat(cached) if cached else date.today() - timedelta(days=DEFAULT_FIRST_SYNC_DAYS)
    db.set_meta(conn, "history_start", found.isoformat())
    db.set_meta(conn, "history_start_checked", _now())
    return found


def run_once(*, backfill_seconds: float | None = BACKFILL_SLICE_S, log=lambda _m: None) -> dict[str, Any]:
    """Incremental sync, then (time-boxed) backfill. Raises NotLoggedInError if there are no tokens."""
    from .client import get_client
    from .demo import is_demo
    from .sync import backfill, sync

    s = get_settings()
    with sync_lock(s.db_path) as got:
        if not got:
            return {"skipped": "another sync is already running"}
        conn = db.connect(s.db_path)
        try:
            if is_demo(conn):
                return {"skipped": "demo database (synthetic data); auto-sync is off for it"}
            client = get_client()
            db.set_meta(conn, "auto_sync_started", _now())
            recent = sync(client, conn, log=log)
            errors = {k: v["error"] for k, v in recent.items() if isinstance(v, dict) and v.get("error")}
            result: dict[str, Any] = {"recent": recent, "rate_limited": any("rate limited" in e for e in errors.values())}
            if not result["rate_limited"]:
                floor = ensure_history_start(client, conn)
                deadline = time.monotonic() + backfill_seconds if backfill_seconds else None
                hist = backfill(client, conn, floor=floor, deadline=deadline, log=log)
                result["history"] = hist
                result["rate_limited"] = hist["rate_limited"]
                hist_errors = {k: v["error"] for k, v in hist["datasets"].items() if v.get("error")}
                errors.update({f"{k} (history)": v for k, v in hist_errors.items()})
            result["history_done"] = bool(result.get("history", {}).get("done"))
            msg = "rate limited by Garmin; will retry later" if result["rate_limited"] else (
                f"{len(errors)} dataset(s) had errors" if errors else "ok")
            db.set_meta(conn, "auto_sync_last_run", _now())
            db.set_meta(conn, "auto_sync_last_status", msg)
            result["errors"] = errors
            return result
        finally:
            conn.close()


# ---------------------------------------------------------------- background thread


class AutoSync:
    def __init__(self, interval_min: int):
        self.interval_min = interval_min
        self.running = False
        self.last_status: str | None = None
        self.next_run: datetime | None = None
        self._wake = threading.Event()
        self._backoff_min = interval_min

    def start(self) -> None:
        threading.Thread(target=self._loop, name="garmin-auto-sync", daemon=True).start()

    def trigger(self) -> None:
        """Run now instead of waiting for the next interval."""
        self._wake.set()

    def _loop(self) -> None:
        from .client import NotLoggedInError

        time.sleep(3)  # let the client finish connecting first
        while True:
            self.running, wait_s = True, self.interval_min * 60
            try:
                r = run_once(log=_log)
                if "skipped" in r:
                    self.last_status = r["skipped"]
                elif r["rate_limited"]:
                    self._backoff_min = min(self._backoff_min * 2, MAX_BACKOFF_MIN)
                    wait_s = self._backoff_min * 60
                    self.last_status = f"rate limited by Garmin; retrying in {self._backoff_min} min"
                else:
                    self._backoff_min = self.interval_min
                    self.last_status = "ok" if not r["errors"] else f"errors: {r['errors']}"
                    if not r["history_done"]:
                        wait_s = CONTINUE_AFTER_S  # more history to load
            except NotLoggedInError:
                self.last_status = "not logged in: run `uv run garmin-mcp login` in a terminal"
                if not (get_settings().tokenstore / "garmin_tokens.json").exists():
                    wait_s = 30  # cheap file check: start syncing soon after the user logs in
            except Exception as e:  # never let the thread die
                self.last_status = f"error: {type(e).__name__}: {e}"
                _log(self.last_status)
            finally:
                self.running = False
            self.next_run = datetime.now(UTC) + timedelta(seconds=wait_s)
            self._wake.wait(wait_s)
            self._wake.clear()


WORKER: AutoSync | None = None


def start_background() -> AutoSync | None:
    global WORKER
    minutes = interval_minutes()
    if minutes <= 0:
        _log("off (GARMIN_MCP_SYNC_MINUTES=0)")
        return None
    if WORKER is None:
        WORKER = AutoSync(minutes)
        WORKER.start()
        _log(f"on, every {minutes} min")
    return WORKER


# ---------------------------------------------------------------- status for tools and the dashboard


def status(conn: Any) -> dict[str, Any]:
    """Auto-sync and history coverage, readable by any process sharing the database."""
    from .demo import is_demo
    from .sync import RANGE_DATASETS

    s = get_settings()
    floor = db.get_meta(conn, "history_start")
    states = {r["dataset"]: dict(r) for r in conn.execute("SELECT * FROM sync_state")}
    earliest = [states[n]["earliest"] for n in RANGE_DATASETS if n in states and states[n]["earliest"]]
    newest = [states[n]["synced_through"] for n in RANGE_DATASETS if n in states and states[n]["synced_through"]]
    out: dict[str, Any] = {
        "enabled": interval_minutes() > 0 and not is_demo(conn),
        "interval_min": interval_minutes(),
        "demo": is_demo(conn),
        "logged_in": (s.tokenstore / "garmin_tokens.json").exists(),
        "syncing_now": sync_in_progress(s.db_path),
        "last_run": db.get_meta(conn, "auto_sync_last_run"),
        "last_status": (WORKER.last_status if WORKER and WORKER.last_status else db.get_meta(conn, "auto_sync_last_status")),
        "next_run": WORKER.next_run.isoformat(timespec="seconds") if WORKER and WORKER.next_run else None,
        "synced_through": min(newest) if newest else None,
        "history_start": floor,
        "history_loaded_from": max(earliest) if earliest else None,  # every dataset reaches back at least this far
    }
    if floor and earliest and newest:
        total = (date.fromisoformat(max(newest)) - date.fromisoformat(floor)).days or 1
        missing = sum(
            max(0, (date.fromisoformat(states[n]["earliest"]) - date.fromisoformat(floor)).days)
            for n in RANGE_DATASETS if n in states and states[n]["earliest"]
        ) / len(earliest)
        out["history_pct"] = round(100 * (1 - missing / total), 1)
        out["history_complete"] = all(e <= floor for e in earliest) and len(earliest) == len(RANGE_DATASETS)
    else:
        out["history_pct"], out["history_complete"] = (None, False)
    return out
