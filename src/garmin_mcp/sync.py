"""Pull Garmin Connect data into the local SQLite cache, incrementally.

Each dataset remembers the window it has fetched (sync_state). A plain sync fetches
from a few days before the newest fetched date up to today, because Garmin fills
some values in late (sleep, HRV, training readiness). Passing `since` backfills.

Range endpoints are read in 28-day chunks with a short pause between requests, and
progress is saved after every chunk, so an interrupted or rate-limited sync resumes
where it stopped.

`backfill` walks the other way: from the oldest date fetched so far back to the start of
the account's history (the oldest activity), so every year ends up in the cache.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from typing import Any

from garminconnect import Garmin, GarminConnectTooManyRequestsError

from . import db

CHUNK_DAYS = 28
ACTIVITY_CHUNK_DAYS = 365
OVERLAP_DAYS = 3
DEFAULT_FIRST_SYNC_DAYS = 365
PAUSE_S = 0.6
BACKFILL_PAUSE_S = 1.0  # gentler: backfills are long and nobody is waiting on them
MAX_CHUNK_FAILURES = 3  # a chunk that keeps failing (not a rate limit) is skipped after this many tries

# ---------- small helpers for defensive JSON extraction ----------


def _num(v: Any) -> float | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _nonneg(v: Any) -> float | None:
    """Garmin uses -1/-2 for 'not enough data' in stress and similar fields."""
    n = _num(v)
    return n if n is not None and n >= 0 else None


def _get(d: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


def pick(d: Any, *paths: str) -> Any:
    """First non-null value among dotted paths, also looking inside a 'values' sub-dict."""
    for p in paths:
        for root in (d, d.get("values") if isinstance(d, dict) else None):
            v = _get(root, p)
            if v is not None:
                return v
    return None


def _div(v: float | None, by: float) -> float | None:
    return None if v is None else v / by


def _date_from(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):  # epoch millis
        return datetime.fromtimestamp(v / 1000).date().isoformat()
    return str(v)[:10]


def _chunks(start: date, end: date, days: int) -> Iterator[tuple[date, date]]:
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=days - 1), end)
        yield cur, stop
        cur = stop + timedelta(days=1)


# ---------- extractors: Garmin JSON -> table rows ----------


def activity_row(a: dict) -> dict:
    speed = _num(a.get("averageSpeed"))  # m/s
    start = a.get("startTimeLocal")
    return {
        "activity_id": int(a["activityId"]),
        "start_time_local": start,
        "date": _date_from(start),
        "activity_type": _get(a, "activityType.typeKey"),
        "name": a.get("activityName"),
        "distance_km": _div(_num(a.get("distance")), 1000),
        "duration_min": _div(_num(a.get("duration")), 60),
        "moving_duration_min": _div(_num(a.get("movingDuration")), 60),
        "elevation_gain_m": _num(a.get("elevationGain")),
        "avg_hr": _num(a.get("averageHR")),
        "max_hr": _num(a.get("maxHR")),
        "calories": _num(a.get("calories")),
        "avg_speed_kmh": speed * 3.6 if speed else None,
        "avg_pace_min_per_km": (1000 / speed) / 60 if speed else None,
        "avg_power_w": _num(a.get("avgPower")),
        "aerobic_te": _num(a.get("aerobicTrainingEffect")),
        "anaerobic_te": _num(a.get("anaerobicTrainingEffect")),
        "training_load": _num(a.get("activityTrainingLoad")),
        "vo2max": _num(a.get("vO2MaxValue")),
        "steps": _num(a.get("steps")),
        "avg_cadence": _num(
            pick(a, "averageRunningCadenceInStepsPerMinute", "averageBikingCadenceInRevPerMinute")
        ),
        "raw": a,
    }


def daily_row(d: dict) -> dict:
    return {
        "date": d.get("calendarDate"),
        "steps": _num(d.get("totalSteps")),
        "distance_km": _div(_num(d.get("totalDistanceMeters")), 1000),
        "total_kcal": _num(d.get("totalKilocalories")),
        "active_kcal": _num(d.get("activeKilocalories")),
        "resting_hr": _num(d.get("restingHeartRate")),
        "min_hr": _num(d.get("minHeartRate")),
        "max_hr": _num(d.get("maxHeartRate")),
        "avg_stress": _nonneg(d.get("averageStressLevel")),
        "max_stress": _nonneg(d.get("maxStressLevel")),
        "body_battery_high": _num(d.get("bodyBatteryHighestValue")),
        "body_battery_low": _num(d.get("bodyBatteryLowestValue")),
        "moderate_intensity_min": _num(d.get("moderateIntensityMinutes")),
        "vigorous_intensity_min": _num(d.get("vigorousIntensityMinutes")),
        "floors_up": _num(d.get("floorsAscended")),
        "avg_spo2": _num(d.get("averageSpo2")),
        "avg_respiration": _num(d.get("avgWakingRespirationValue")),
        "raw": d,
    }


def sleep_row(s: dict, score: float | None = None) -> dict:
    hours = lambda *p: _div(_num(pick(s, *p)), 3600)  # noqa: E731
    return {
        "date": s.get("calendarDate"),
        "sleep_hours": hours("totalSleepTimeInSeconds", "sleepTimeSeconds", "totalSleepSeconds"),
        "deep_hours": hours("deepTime", "deepSleepSeconds"),
        "light_hours": hours("lightTime", "lightSleepSeconds"),
        "rem_hours": hours("remTime", "remSleepSeconds"),
        "awake_hours": hours("awakeTime", "awakeSleepSeconds"),
        "sleep_score": score if score is not None else _num(
            pick(s, "sleepScore", "overallSleepScore", "sleepScores.overall.value", "sleepScoreValue")
        ),
        "resting_hr": _num(pick(s, "restingHeartRate")),
        "avg_overnight_hrv": _num(pick(s, "avgOvernightHrv")),
        "body_battery_change": _num(pick(s, "bodyBatteryChange")),
        "raw": s,
    }


def hrv_row(h: dict) -> dict:
    return {
        "date": h.get("calendarDate"),
        "last_night_avg": _num(h.get("lastNightAvg")),
        "weekly_avg": _num(h.get("weeklyAvg")),
        "last_night_5min_high": _num(h.get("lastNight5MinHigh")),
        "baseline_low": _num(_get(h, "baseline.balancedLow")),
        "baseline_high": _num(_get(h, "baseline.balancedUpper")),
        "status": h.get("status"),
        "raw": h,
    }


def _kg(v: Any) -> float | None:
    n = _num(v)
    if n is None:
        return None
    return n / 1000 if n > 1000 else n  # Garmin reports grams


def weight_row(w: dict) -> dict:
    return {
        "date": _date_from(w.get("calendarDate") or w.get("date") or w.get("samplePk")),
        "weight_kg": _kg(w.get("weight")),
        "bmi": _num(w.get("bmi")),
        "body_fat_pct": _num(w.get("bodyFat")),
        "muscle_mass_kg": _kg(w.get("muscleMass")),
        "body_water_pct": _num(w.get("bodyWater")),
        "raw": w,
    }


def vo2max_rows(entry: dict) -> list[dict]:
    rows = []
    for key, sport in (("generic", "running"), ("cycling", "cycling")):
        m = entry.get(key)
        if not isinstance(m, dict):
            continue
        value = _num(m.get("vo2MaxPreciseValue")) or _num(m.get("vo2MaxValue"))
        if value is None or not m.get("calendarDate"):
            continue
        rows.append(
            {
                "date": m["calendarDate"],
                "sport": sport,
                "vo2max": value,
                "fitness_age": _num(m.get("fitnessAge")),
                "raw": m,
            }
        )
    return rows


RUNNING_PR_LABELS = {1: "1 km", 2: "1 mile", 3: "5 km", 4: "10 km", 5: "Half marathon", 6: "Marathon", 7: "Longest run"}


def pr_row(p: dict) -> dict:
    atype = p.get("activityType") or "unknown"
    type_id = p.get("typeId")
    label = RUNNING_PR_LABELS.get(type_id) if atype == "running" else None
    return {
        "pr_key": f"{atype}:{type_id}",
        "activity_type": atype,
        "type_id": type_id,
        "label": label or p.get("prTypeLabelKey") or f"type {type_id}",
        "value": _num(p.get("value")),
        "activity_id": p.get("activityId"),
        "date": _date_from(p.get("activityStartDateTimeLocal") or p.get("prStartTimeGmtFormatted")),
        "raw": p,
    }


# ---------- per-dataset fetchers: (client, start, end) -> rows ----------


def _fetch_daily(g: Garmin, s: str, e: str) -> list[dict]:
    data = g.get_daily_summaries(s, e)
    items = data.get("data") if isinstance(data, dict) else data
    return [daily_row(d) for d in items or [] if d.get("calendarDate")]


def _fetch_sleep(g: Garmin, s: str, e: str) -> list[dict]:
    rows = g.get_sleep_daily(s, e)
    scores: dict[str, float | None] = {}
    try:
        for sc in g.get_sleep_scores_daily(s, e) or []:
            d = sc.get("calendarDate")
            if d:
                scores[d] = _num(pick(sc, "value", "sleepScore", "overallScore"))
    except Exception:  # scores are a bonus; don't fail the chunk for them
        pass
    return [sleep_row(r, scores.get(r.get("calendarDate"))) for r in rows if r.get("calendarDate")]


def _fetch_hrv(g: Garmin, s: str, e: str) -> list[dict]:
    data = g.get_hrv_data_range(s, e) or {}
    items = data.get("hrvSummaries") if isinstance(data, dict) else data
    return [hrv_row(h) for h in items or [] if h.get("calendarDate")]


def _fetch_weight(g: Garmin, s: str, e: str) -> list[dict]:
    data = g.get_body_composition(s, e) or {}
    items = data.get("dateWeightList") if isinstance(data, dict) else data
    by_date: dict[str, dict] = {}
    for w in items or []:
        row = weight_row(w)
        if row["date"] and row["weight_kg"]:
            by_date[row["date"]] = row  # last weigh-in of the day wins
    return list(by_date.values())


def _fetch_vo2max(g: Garmin, s: str, e: str) -> list[dict]:
    data = g.get_max_metrics_range(s, e) or []
    items = data if isinstance(data, list) else [data]
    return [r for entry in items if isinstance(entry, dict) for r in vo2max_rows(entry)]


def _fetch_readiness(g: Garmin, s: str, e: str) -> list[dict]:
    latest: dict[str, dict] = {}
    for r in g.get_training_readiness_range(s, e) or []:
        d = r.get("calendarDate")
        if not d:
            continue
        if d not in latest or str(r.get("timestamp", "")) >= str(latest[d].get("timestamp", "")):
            latest[d] = r
    return [
        {"date": d, "score": _num(r.get("score")), "level": r.get("level"), "raw": r} for d, r in latest.items()
    ]


def _fetch_activities(g: Garmin, s: str, e: str) -> list[dict]:
    return [activity_row(a) for a in g.get_activities_by_date(s, e, sortorder="asc") if a.get("activityId")]


RANGE_DATASETS: dict[str, tuple[str, Callable[[Garmin, str, str], list[dict]], int]] = {
    # dataset: (table, fetcher, chunk days)
    "activities": ("activities", _fetch_activities, ACTIVITY_CHUNK_DAYS),
    "daily": ("daily", _fetch_daily, CHUNK_DAYS),
    "sleep": ("sleep", _fetch_sleep, CHUNK_DAYS),
    "hrv": ("hrv", _fetch_hrv, CHUNK_DAYS),
    "weight": ("weight", _fetch_weight, CHUNK_DAYS),
    "vo2max": ("vo2max", _fetch_vo2max, CHUNK_DAYS),
    "training_readiness": ("training_readiness", _fetch_readiness, CHUNK_DAYS),
}
ALL_DATASETS = [*RANGE_DATASETS, "personal_records"]


def _start_for(conn: sqlite3.Connection, dataset: str, since: date | None, today: date) -> date:
    if since:
        return since
    state = db.get_state(conn, dataset)
    if state and state["synced_through"]:
        return date.fromisoformat(state["synced_through"]) - timedelta(days=OVERLAP_DAYS)
    return today - timedelta(days=DEFAULT_FIRST_SYNC_DAYS)


def sync(
    client: Garmin,
    conn: sqlite3.Connection,
    *,
    since: date | None = None,
    until: date | None = None,
    datasets: list[str] | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Sync the chosen datasets. Returns per-dataset row counts and any errors."""
    today = until or date.today()
    chosen = datasets or ALL_DATASETS
    unknown = set(chosen) - set(ALL_DATASETS)
    if unknown:
        raise ValueError(f"Unknown datasets {sorted(unknown)}; choose from {ALL_DATASETS}")

    report: dict[str, Any] = {}
    for name in chosen:
        if name == "personal_records":
            try:
                prs = client.get_personal_record() or []
                n = db.upsert(conn, "personal_records", [pr_row(p) for p in prs])
                db.update_state(conn, name, start=None, end=today.isoformat())
                report[name] = {"rows": n}
            except GarminConnectTooManyRequestsError:
                report[name] = {"error": "rate limited by Garmin; try again later"}
                break
            except Exception as e:  # keep going with the other datasets
                report[name] = {"error": f"{type(e).__name__}: {e}"}
            continue

        table, fetch, chunk_days = RANGE_DATASETS[name]
        start = _start_for(conn, name, since, today)
        total, stopped = 0, None
        for cs, ce in _chunks(start, today, chunk_days):
            try:
                rows = fetch(client, cs.isoformat(), ce.isoformat())
            except GarminConnectTooManyRequestsError:
                stopped = f"rate limited by Garmin at {cs}; progress saved, re-run later to resume"
                break
            except Exception as e:
                stopped = f"{type(e).__name__} at {cs}: {e}"
                break
            total += db.upsert(conn, table, rows)
            db.update_state(conn, name, start=cs.isoformat(), end=ce.isoformat())
            log(f"  {name}: {cs} → {ce}  +{len(rows)}")
            time.sleep(PAUSE_S)
        report[name] = {"rows": total, "from": start.isoformat(), "to": today.isoformat()}
        if stopped:
            report[name]["error"] = stopped
            db.update_state(conn, name, status=stopped)
            if "rate limited" in stopped:
                break
    return report


# ---------- full history ----------


def history_start(client: Garmin) -> date | None:
    """Date of the oldest activity on the account, or None if it has none (two requests)."""
    total = client.count_activities()
    if not total:
        return None
    page = client.get_activities(start=max(0, total - 20), limit=20)  # newest first, so the tail is the oldest
    items = page if isinstance(page, list) else (page or {}).get("activityList") or []
    dates = [d for a in items if (d := _date_from(a.get("startTimeLocal") or a.get("startTimeGMT")))]
    return date.fromisoformat(min(dates)) if dates else None


def backfill(
    client: Garmin,
    conn: sqlite3.Connection,
    *,
    floor: date,
    datasets: list[str] | None = None,
    deadline: float | None = None,
    pause: float = BACKFILL_PAUSE_S,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Fetch older history, chunk by chunk going back in time, until each dataset reaches `floor`.

    Only datasets that already have a first sync are extended. Stops early (progress kept)
    when Garmin rate-limits or `deadline` (a time.monotonic() value) passes; report["done"]
    says whether everything reached the floor.
    """
    chosen = datasets or list(RANGE_DATASETS)
    report: dict[str, Any] = {"floor": floor.isoformat(), "datasets": {}}
    out_of_time = rate_limited = False
    for name in chosen:
        table, fetch, chunk_days = RANGE_DATASETS[name]
        state = db.get_state(conn, name)
        if not state or not state["earliest"]:
            report["datasets"][name] = {"skipped": "no first sync yet"}
            continue
        end = date.fromisoformat(state["earliest"]) - timedelta(days=1)
        rows_added, info = 0, {}
        while end >= floor:
            if deadline is not None and time.monotonic() > deadline:
                out_of_time = True
                break
            start = max(floor, end - timedelta(days=chunk_days - 1))
            try:
                rows = fetch(client, start.isoformat(), end.isoformat())
            except GarminConnectTooManyRequestsError:
                rate_limited = True
                info["error"] = f"rate limited by Garmin at {start}; will resume later"
                break
            except Exception as e:
                if _note_failure(conn, name, start) < MAX_CHUNK_FAILURES:
                    info["error"] = f"{type(e).__name__} at {start}: {e}; will retry later"
                    break
                info.setdefault("skipped_windows", []).append(f"{start}..{end}: {type(e).__name__}")
                rows = []  # give up on this window so the rest of history still arrives
            rows_added += db.upsert(conn, table, rows)
            db.update_state(conn, name, start=start.isoformat(), end=end.isoformat())
            log(f"  {name}: {start} → {end}  +{len(rows)} (history)")
            end = start - timedelta(days=1)
            time.sleep(pause)
        info.update(rows=rows_added, earliest=(end + timedelta(days=1)).isoformat())
        report["datasets"][name] = info
        if rate_limited or out_of_time:
            break
    report["rate_limited"] = rate_limited
    report["done"] = not rate_limited and not out_of_time and all(
        (st := db.get_state(conn, n)) is not None and st["earliest"] and st["earliest"] <= floor.isoformat()
        for n in chosen
    )
    return report


def _note_failure(conn: sqlite3.Connection, dataset: str, start: date) -> int:
    """Count consecutive failures of the same backfill chunk; returns the new count."""
    key = f"backfill_fail:{dataset}"
    prev = (db.get_meta(conn, key) or "").split("|")
    count = int(prev[1]) + 1 if len(prev) == 2 and prev[0] == start.isoformat() else 1
    db.set_meta(conn, key, f"{start.isoformat()}|{count}")
    return count
