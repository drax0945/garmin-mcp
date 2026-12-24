"""Local SQLite cache of Garmin history.

Every table keeps the untouched Garmin JSON in a `raw` column, next to typed columns
in friendly units (km, minutes, hours, kg). If a field you want has no column, it is
still reachable with SQLite's json_extract(raw, '$.someField').
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    activity_id         INTEGER PRIMARY KEY,
    start_time_local    TEXT,    -- 'YYYY-MM-DD HH:MM:SS'
    date                TEXT,    -- 'YYYY-MM-DD' (local)
    activity_type       TEXT,    -- Garmin typeKey: running, trail_running, cycling, strength_training ...
    name                TEXT,
    distance_km         REAL,
    duration_min        REAL,
    moving_duration_min REAL,
    elevation_gain_m    REAL,
    avg_hr              REAL,
    max_hr              REAL,
    calories            REAL,
    avg_speed_kmh       REAL,
    avg_pace_min_per_km REAL,
    avg_power_w         REAL,
    aerobic_te          REAL,    -- training effect 0-5
    anaerobic_te        REAL,
    training_load       REAL,
    vo2max              REAL,
    steps               INTEGER,
    avg_cadence         REAL,
    raw                 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activities_date ON activities(date);
CREATE INDEX IF NOT EXISTS idx_activities_type ON activities(activity_type);

CREATE TABLE IF NOT EXISTS daily (
    date                    TEXT PRIMARY KEY,
    steps                   INTEGER,
    distance_km             REAL,
    total_kcal              REAL,
    active_kcal             REAL,
    resting_hr              REAL,
    min_hr                  REAL,
    max_hr                  REAL,
    avg_stress              REAL,
    max_stress              REAL,
    body_battery_high       REAL,
    body_battery_low        REAL,
    moderate_intensity_min  REAL,
    vigorous_intensity_min  REAL,
    floors_up               REAL,
    avg_spo2                REAL,
    avg_respiration         REAL,
    raw                     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sleep (
    date                TEXT PRIMARY KEY,   -- the morning the night ended
    sleep_hours         REAL,
    deep_hours          REAL,
    light_hours         REAL,
    rem_hours           REAL,
    awake_hours         REAL,
    sleep_score         REAL,
    resting_hr          REAL,
    avg_overnight_hrv   REAL,
    body_battery_change REAL,
    raw                 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hrv (
    date                 TEXT PRIMARY KEY,
    last_night_avg       REAL,
    weekly_avg           REAL,
    last_night_5min_high REAL,
    baseline_low         REAL,
    baseline_high        REAL,
    status               TEXT,
    raw                  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weight (
    date            TEXT PRIMARY KEY,
    weight_kg       REAL,
    bmi             REAL,
    body_fat_pct    REAL,
    muscle_mass_kg  REAL,
    body_water_pct  REAL,
    raw             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vo2max (
    date        TEXT,
    sport       TEXT,   -- 'running' (Garmin's "generic") or 'cycling'
    vo2max      REAL,
    fitness_age REAL,
    raw         TEXT NOT NULL,
    PRIMARY KEY (date, sport)
);

CREATE TABLE IF NOT EXISTS training_readiness (
    date    TEXT PRIMARY KEY,
    score   REAL,
    level   TEXT,
    raw     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS personal_records (
    pr_key          TEXT PRIMARY KEY,   -- '<activity_type>:<type_id>'
    activity_type   TEXT,
    type_id         INTEGER,
    label           TEXT,
    value           REAL,               -- seconds for time records, meters for distance records
    activity_id     INTEGER,
    date            TEXT,
    raw             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    dataset         TEXT PRIMARY KEY,
    earliest        TEXT,   -- oldest date fetched so far
    synced_through  TEXT,   -- newest date fetched so far
    last_run        TEXT,
    last_status     TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key     TEXT PRIMARY KEY,   -- history_start, auto_sync_last_run, ...
    value   TEXT
);
"""

# Tables a person (or the model) would query. sync_state is bookkeeping.
DATA_TABLES = (
    "activities",
    "daily",
    "sleep",
    "hrv",
    "weight",
    "vo2max",
    "training_readiness",
    "personal_records",
)


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # The server's background sync and tool calls share the file; wait for a writer instead of failing.
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def upsert(conn: sqlite3.Connection, table: str, rows: Iterable[dict[str, Any]]) -> int:
    """Insert or replace rows. Column names come from our own extractors, never from input."""
    rows = list(rows)
    if not rows:
        return 0
    cols = list(rows[0].keys())
    sql = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    values = []
    for r in rows:
        values.append(
            tuple(json.dumps(r[c], default=str) if c == "raw" and not isinstance(r[c], str) else r[c] for c in cols)
        )
    with conn:
        conn.executemany(sql, values)
    return len(rows)


def get_state(conn: sqlite3.Connection, dataset: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sync_state WHERE dataset = ?", (dataset,)).fetchone()


def update_state(
    conn: sqlite3.Connection,
    dataset: str,
    *,
    start: str | None = None,
    end: str | None = None,
    status: str = "ok",
) -> None:
    """Widen the dataset's fetched window to include [start, end] and stamp the run."""
    prev = get_state(conn, dataset)
    earliest = min(filter(None, [prev["earliest"] if prev else None, start]), default=None)
    through = max(filter(None, [prev["synced_through"] if prev else None, end]), default=None)
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO sync_state (dataset, earliest, synced_through, last_run, last_status) "
            "VALUES (?, ?, ?, ?, ?)",
            (dataset, earliest, through, datetime.now(UTC).isoformat(timespec="seconds"), status),
        )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


# ---------- read-only access for ad-hoc SQL ----------

_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}


def _authorizer(action: int, *_args: Any) -> int:
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def run_readonly_query(db_path: Path, sql: str, params: tuple = (), max_rows: int = 500) -> dict[str, Any]:
    """Run one SELECT on a read-only connection. Writes, ATTACH and PRAGMA are refused."""
    if not db_path.exists():
        raise FileNotFoundError(f"No database at {db_path}. Run a sync first.")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.set_authorizer(_authorizer)
        # Abort runaway queries (~ a few seconds of VM steps).
        steps = {"n": 0}

        def _progress() -> int:
            steps["n"] += 1
            return 1 if steps["n"] > 20_000 else 0

        conn.set_progress_handler(_progress, 1_000)
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        return {
            "columns": cols,
            "rows": [list(r) for r in rows[:max_rows]],
            "row_count": min(len(rows), max_rows),
            "truncated": truncated,
        }
    finally:
        conn.close()


def describe(conn: sqlite3.Connection) -> dict[str, Any]:
    """Tables, columns, row counts and date coverage."""
    out: dict[str, Any] = {}
    for t in DATA_TABLES:
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        info: dict[str, Any] = {"rows": n, "columns": cols}
        if "date" in cols and n:
            lo, hi = conn.execute(f"SELECT MIN(date), MAX(date) FROM {t}").fetchone()
            info["date_range"] = [lo, hi]
        out[t] = info
    out["sync_state"] = [dict(r) for r in conn.execute("SELECT * FROM sync_state ORDER BY dataset")]
    if out["activities"]["rows"]:
        out["activity_types"] = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT activity_type, COUNT(*) FROM activities GROUP BY activity_type ORDER BY COUNT(*) DESC"
            )
        }
    return out
