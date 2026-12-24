"""Named metrics, period aggregation, trend statistics, period comparison and records."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

import numpy as np
import pandas as pd

Period = Literal["day", "week", "month", "quarter", "year"]
_PANDAS_PERIOD = {"day": "D", "week": "W", "month": "M", "quarter": "Q", "year": "Y"}


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    unit: str
    table: str
    expr: str  # SQL expression for the per-row value
    agg: str  # how values combine within a period: mean | sum | count | pace | speed
    higher_is_better: bool | None
    where: str = ""
    activity: bool = False  # comes from the activities table; can filter by activity_type

    @property
    def fill_zero(self) -> bool:
        # No activity in a period really means zero distance/time/count.
        return self.activity and self.agg in ("sum", "count")


_M = Metric
METRICS: dict[str, Metric] = {
    m.name: m
    for m in [
        # ---- daily wellness ----
        _M("steps", "Steps", "steps/day", "daily", "steps", "mean", True),
        _M("daily_distance_km", "Distance moved (all day)", "km/day", "daily", "distance_km", "mean", True),
        _M("active_kcal", "Active calories", "kcal/day", "daily", "active_kcal", "mean", True),
        _M("total_kcal", "Total calories", "kcal/day", "daily", "total_kcal", "mean", None),
        _M("resting_hr", "Resting heart rate", "bpm", "daily", "resting_hr", "mean", False),
        _M("stress", "Average stress", "0-100", "daily", "avg_stress", "mean", False),
        _M("body_battery_high", "Body Battery peak", "0-100", "daily", "body_battery_high", "mean", True),
        _M("body_battery_low", "Body Battery low", "0-100", "daily", "body_battery_low", "mean", True),
        _M(
            "intensity_minutes",
            "Intensity minutes (vigorous counts double)",
            "min",
            "daily",
            "COALESCE(moderate_intensity_min,0) + 2*COALESCE(vigorous_intensity_min,0)",
            "sum",
            True,
        ),
        _M("floors", "Floors climbed", "floors/day", "daily", "floors_up", "mean", True),
        # ---- sleep / recovery ----
        _M("sleep_hours", "Sleep duration", "h", "sleep", "sleep_hours", "mean", True),
        _M("deep_sleep_hours", "Deep sleep", "h", "sleep", "deep_hours", "mean", True),
        _M("rem_sleep_hours", "REM sleep", "h", "sleep", "rem_hours", "mean", True),
        _M("sleep_score", "Sleep score", "0-100", "sleep", "sleep_score", "mean", True),
        _M("hrv", "Overnight HRV", "ms", "hrv", "last_night_avg", "mean", True),
        _M("training_readiness", "Training readiness", "0-100", "training_readiness", "score", "mean", True),
        # ---- body / fitness ----
        _M("weight_kg", "Weight", "kg", "weight", "weight_kg", "mean", None),
        _M("body_fat_pct", "Body fat", "%", "weight", "body_fat_pct", "mean", False),
        _M("vo2max", "VO2 max (running)", "ml/kg/min", "vo2max", "vo2max", "mean", True, "sport = 'running'"),
        _M("vo2max_cycling", "VO2 max (cycling)", "ml/kg/min", "vo2max", "vo2max", "mean", True, "sport = 'cycling'"),
        # ---- activities (filter with activity_type) ----
        _M("activity_count", "Activities", "count", "activities", "1", "count", True, activity=True),
        _M("distance_km", "Activity distance", "km", "activities", "distance_km", "sum", True, activity=True),
        _M("duration_hours", "Activity time", "h", "activities", "duration_min / 60.0", "sum", True, activity=True),
        _M("elevation_gain_m", "Elevation gain", "m", "activities", "elevation_gain_m", "sum", True, activity=True),
        _M("training_load", "Training load", "load", "activities", "training_load", "sum", None, activity=True),
        _M("activity_kcal", "Activity calories", "kcal", "activities", "calories", "sum", True, activity=True),
        _M("pace_min_per_km", "Average pace", "min/km", "activities", "distance_km", "pace", False, activity=True),
        _M("speed_kmh", "Average speed", "km/h", "activities", "distance_km", "speed", True, activity=True),
        _M("activity_avg_hr", "Activity avg heart rate", "bpm", "activities", "avg_hr", "mean", None, activity=True),
    ]
}


def metric_catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": m.name,
            "label": m.label,
            "unit": m.unit,
            "source_table": m.table,
            "combine": m.agg,
            "higher_is_better": m.higher_is_better,
            "filter_by_activity_type": m.activity,
        }
        for m in METRICS.values()
    ]


def get_metric(name: str) -> Metric:
    try:
        return METRICS[name]
    except KeyError:
        raise ValueError(f"Unknown metric '{name}'. Known metrics: {', '.join(METRICS)}") from None


def default_range(start: str | None, end: str | None, days: int = 90) -> tuple[str, str]:
    end_d = date.fromisoformat(end) if end else date.today()
    start_d = date.fromisoformat(start) if start else end_d - timedelta(days=days - 1)
    if start_d > end_d:
        raise ValueError(f"start {start_d} is after end {end_d}")
    return start_d.isoformat(), end_d.isoformat()


def _rows(conn: sqlite3.Connection, m: Metric, start: str, end: str, activity_type: str | None) -> pd.DataFrame:
    where = ["date BETWEEN ? AND ?"]
    params: list[Any] = [start, end]
    if m.where:
        where.append(m.where)
    if activity_type:
        if not m.activity:
            raise ValueError(f"'{m.name}' is not an activity metric, so activity_type does not apply")
        where.append("activity_type LIKE ?")
        params.append(f"%{activity_type.strip().lower()}%")
    extra = ", duration_min" if m.agg in ("pace", "speed") else ""
    sql = f"SELECT date, {m.expr} AS value{extra} FROM {m.table} WHERE {' AND '.join(where)}"
    df = pd.read_sql_query(sql, conn, params=params)
    df = df.dropna(subset=["value"])
    if m.agg in ("pace", "speed"):
        df = df[(df["value"] > 0) & (df["duration_min"] > 0)]
    df["date"] = pd.to_datetime(df["date"])
    return df


def metric_series(
    conn: sqlite3.Connection,
    metric: str,
    start: str,
    end: str,
    period: Period = "week",
    activity_type: str | None = None,
) -> pd.DataFrame:
    """One row per period: period start, value, and how many raw records went into it."""
    m = get_metric(metric)
    freq = _PANDAS_PERIOD[period]
    df = _rows(conn, m, start, end, activity_type)
    full = pd.period_range(start, end, freq=freq).start_time

    if df.empty:
        out = pd.DataFrame({"period": full, "value": 0.0 if m.fill_zero else np.nan, "n": 0})
        return out

    df["period"] = df["date"].dt.to_period(freq).dt.start_time
    g = df.groupby("period")
    if m.agg == "sum":
        val = g["value"].sum()
    elif m.agg == "count":
        val = g["value"].count().astype(float)
    elif m.agg == "pace":  # time-weighted: total minutes / total km
        val = g["duration_min"].sum() / g["value"].sum()
    elif m.agg == "speed":
        val = g["value"].sum() / (g["duration_min"].sum() / 60)
    else:
        val = g["value"].mean()
    out = pd.DataFrame({"value": val, "n": g.size()}).reindex(full)
    out.index.name = "period"
    out["n"] = out["n"].fillna(0).astype(int)
    if m.fill_zero:
        out["value"] = out["value"].fillna(0.0)
    return out.reset_index()


def last_period_is_partial(end: str, period: Period) -> bool:
    """True when `end` falls before the last day of its week/month/..., i.e. the bucket is still filling."""
    if period == "day":
        return False
    return pd.Period(end, freq=_PANDAS_PERIOD[period]).end_time.date() > date.fromisoformat(end)


def series_to_records(df: pd.DataFrame, period: Period, digits: int = 2) -> list[dict[str, Any]]:
    fmt = "%Y-%m-%d"
    return [
        {
            "period": p.strftime(fmt),
            "value": None if pd.isna(v) else round(float(v), digits),
            "n": int(n),
        }
        for p, v, n in zip(df["period"], df["value"], df["n"], strict=True)
    ]


def _rolling_window(period: Period) -> int:
    return {"day": 7, "week": 4, "month": 3, "quarter": 2, "year": 2}[period]


def trend_summary(df: pd.DataFrame, metric: str, period: Period) -> dict[str, Any]:
    """Direction, slope, recent-vs-previous change, best/worst period and streaks."""
    m = get_metric(metric)
    s = df.dropna(subset=["value"]).reset_index(drop=True)
    out: dict[str, Any] = {"metric": m.name, "label": m.label, "unit": m.unit, "period": period}
    out["periods_with_data"] = int(len(s))
    out["periods_total"] = int(len(df))
    if len(s) < 2:
        out["note"] = "Not enough data for a trend. Sync more history or widen the date range."
        return out

    # Positions in the full timeline so gaps don't distort the slope.
    x = df.index[df["value"].notna()].to_numpy(dtype=float)
    y = s["value"].to_numpy(dtype=float)
    slope, intercept = np.polyfit(x, y, 1)
    fitted = slope * x + intercept
    ss_res = float(((y - fitted) ** 2).sum())
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1 - ss_res / ss_tot if ss_tot else 0.0
    mean = float(y.mean())
    span_change = float(slope * (x[-1] - x[0]))
    rel = span_change / abs(mean) if mean else 0.0

    # Call it a trend only if the slope stands out from the noise (|t| >= 2) and isn't trivially small.
    # A fixed % cutoff fails for metrics like resting HR, where 1-2 bpm over months is a real change.
    n = len(y)
    sxx = float(((x - x.mean()) ** 2).sum())
    se = (ss_res / (n - 2)) ** 0.5 / sxx**0.5 if n > 2 and sxx else float("inf")
    t_stat = float(slope / se) if se and se != float("inf") else (float("inf") if slope else 0.0)
    significant = abs(t_stat) >= 2 and abs(rel) >= 0.01
    direction = "up" if significant and span_change > 0 else "down" if significant else "flat"
    if direction == "flat" or m.higher_is_better is None:
        verdict = "stable" if direction == "flat" else "changing (no better/worse direction for this metric)"
    else:
        good = (direction == "up") == m.higher_is_better
        verdict = "improving" if good else "declining"

    k = max(1, min(_rolling_window(period), len(s) // 2))
    recent, previous = y[-k:].mean(), y[-2 * k : -k].mean()
    best_idx = int(np.argmin(y)) if m.higher_is_better is False else int(np.argmax(y))
    worst_idx = int(np.argmax(y)) if m.higher_is_better is False else int(np.argmin(y))
    fmt = lambda i: s["period"].iloc[i].strftime("%Y-%m-%d")  # noqa: E731

    out.update(
        {
            "direction": direction,
            "verdict": verdict,
            "slope_per_period": round(float(slope), 4),
            "change_over_range": round(span_change, 3),
            "change_over_range_pct": round(100 * rel, 1),
            "fit_r2": round(r2, 3),
            "slope_t_stat": round(t_stat, 2) if np.isfinite(t_stat) else None,
            "mean": round(mean, 3),
            "min": round(float(y.min()), 3),
            "max": round(float(y.max()), 3),
            "first": round(float(y[0]), 3),
            "latest": round(float(y[-1]), 3),
            f"recent_{k}_periods_avg": round(float(recent), 3),
            f"previous_{k}_periods_avg": round(float(previous), 3),
            "recent_vs_previous_pct": round(100 * (recent - previous) / abs(previous), 1) if previous else None,
            "best_period": {"period": fmt(best_idx), "value": round(float(y[best_idx]), 3)},
            "worst_period": {"period": fmt(worst_idx), "value": round(float(y[worst_idx]), 3)},
            "variability_cv_pct": round(100 * float(y.std()) / abs(mean), 1) if mean else None,
        }
    )
    if m.activity and m.agg in ("sum", "count"):
        vals = df["value"].fillna(0).to_numpy()
        streak = 0
        for v in vals[::-1]:
            if v > 0:
                streak += 1
            else:
                break
        longest = cur = 0
        for v in vals:
            cur = cur + 1 if v > 0 else 0
            longest = max(longest, cur)
        out["current_active_streak_periods"] = streak
        out["longest_active_streak_periods"] = longest
    return out


def period_stats(
    conn: sqlite3.Connection, metric: str, start: str, end: str, activity_type: str | None = None
) -> dict[str, Any]:
    m = get_metric(metric)
    daily = metric_series(conn, metric, start, end, "day", activity_type)
    vals = daily["value"].dropna()
    days = len(daily)
    stats: dict[str, Any] = {"start": start, "end": end, "days": days, "days_with_data": int((daily["n"] > 0).sum())}
    if m.agg in ("sum", "count"):
        total = float(vals.sum())
        stats.update({"total": round(total, 2), "per_week": round(total / days * 7, 2) if days else None})
        stats["value"] = stats["total"]
    elif m.agg in ("pace", "speed"):
        df = _rows(conn, m, start, end, activity_type)
        if df.empty:
            stats["value"] = None
        else:
            km, mins = df["value"].sum(), df["duration_min"].sum()
            stats["value"] = round(float(mins / km if m.agg == "pace" else km / (mins / 60)), 3)
    else:
        stats.update(
            {
                "value": round(float(vals.mean()), 2) if len(vals) else None,
                "min": round(float(vals.min()), 2) if len(vals) else None,
                "max": round(float(vals.max()), 2) if len(vals) else None,
            }
        )
    return stats


def compare(
    conn: sqlite3.Connection,
    metric: str,
    a: tuple[str, str],
    b: tuple[str, str],
    activity_type: str | None = None,
) -> dict[str, Any]:
    m = get_metric(metric)
    sa = period_stats(conn, metric, *a, activity_type)
    sb = period_stats(conn, metric, *b, activity_type)
    out: dict[str, Any] = {"metric": m.name, "label": m.label, "unit": m.unit, "period_a": sa, "period_b": sb}
    # Totals over periods of different length aren't comparable; use the weekly rate.
    key = "per_week" if m.agg in ("sum", "count") else "value"
    va, vb = sa.get(key), sb.get(key)
    if va is not None and vb is not None:
        diff = vb - va
        out["compared_on"] = key
        out["difference_b_minus_a"] = round(diff, 3)
        out["difference_pct"] = round(100 * diff / abs(va), 1) if va else None
        if m.higher_is_better is not None and diff:
            out["b_is_better"] = (diff > 0) == m.higher_is_better
    return out


def _fmt_duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    mnt, sec = divmod(rem, 60)
    return f"{h}:{mnt:02d}:{sec:02d}" if h else f"{mnt}:{sec:02d}"


def _top(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> dict[str, Any] | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


def records(conn: sqlite3.Connection, activity_type: str | None = None) -> dict[str, Any]:
    """Garmin's own personal records plus bests computed from the local history."""
    conn.row_factory = sqlite3.Row
    garmin_prs = []
    for r in conn.execute(
        "SELECT activity_type, label, value, date, activity_id FROM personal_records ORDER BY activity_type, type_id"
    ):
        rec = dict(r)
        if rec["activity_type"] == "running" and rec["label"] in {
            "1 km", "1 mile", "5 km", "10 km", "Half marathon", "Marathon"
        }:
            rec["time"] = _fmt_duration(rec["value"])
        garmin_prs.append(rec)

    types = (
        [activity_type]
        if activity_type
        else [
            r[0]
            for r in conn.execute(
                "SELECT activity_type FROM activities WHERE activity_type IS NOT NULL "
                "GROUP BY activity_type ORDER BY COUNT(*) DESC LIMIT 6"
            )
        ]
    )
    cols = "activity_id, date, name, distance_km, duration_min, elevation_gain_m, avg_pace_min_per_km"
    by_type: dict[str, Any] = {}
    for t in types:
        like = f"%{t}%"
        base = f"SELECT {cols} FROM activities WHERE activity_type LIKE ?"
        by_type[t] = {
            "count": conn.execute("SELECT COUNT(*) FROM activities WHERE activity_type LIKE ?", (like,)).fetchone()[0],
            "longest_distance": _top(conn, f"{base} AND distance_km > 0 ORDER BY distance_km DESC LIMIT 1", (like,)),
            "longest_duration": _top(conn, f"{base} ORDER BY duration_min DESC LIMIT 1", (like,)),
            "most_elevation": _top(conn, f"{base} AND elevation_gain_m > 0 ORDER BY elevation_gain_m DESC LIMIT 1", (like,)),
            "fastest_pace_3km_plus": _top(
                conn,
                f"{base} AND distance_km >= 3 AND avg_pace_min_per_km > 0 ORDER BY avg_pace_min_per_km ASC LIMIT 1",
                (like,),
            ),
        }
        week = _top(
            conn,
            "SELECT strftime('%Y-W%W', date) AS week, ROUND(SUM(distance_km), 2) AS distance_km, COUNT(*) AS activities "
            "FROM activities WHERE activity_type LIKE ? GROUP BY week ORDER BY SUM(distance_km) DESC LIMIT 1",
            (like,),
        )
        by_type[t]["biggest_week"] = week

    wellness = {
        "most_steps": _top(conn, "SELECT date, steps FROM daily WHERE steps IS NOT NULL ORDER BY steps DESC LIMIT 1"),
        "lowest_resting_hr": _top(
            conn, "SELECT date, resting_hr FROM daily WHERE resting_hr > 0 ORDER BY resting_hr ASC LIMIT 1"
        ),
        "best_sleep_score": _top(
            conn, "SELECT date, sleep_score FROM sleep WHERE sleep_score IS NOT NULL ORDER BY sleep_score DESC LIMIT 1"
        ),
        "longest_sleep": _top(
            conn, "SELECT date, ROUND(sleep_hours, 2) AS sleep_hours FROM sleep ORDER BY sleep_hours DESC LIMIT 1"
        ),
        "highest_hrv": _top(
            conn, "SELECT date, last_night_avg FROM hrv WHERE last_night_avg IS NOT NULL ORDER BY last_night_avg DESC LIMIT 1"
        ),
        "peak_vo2max": _top(conn, "SELECT date, sport, vo2max FROM vo2max ORDER BY vo2max DESC LIMIT 1"),
        "lowest_weight": _top(conn, "SELECT date, weight_kg FROM weight ORDER BY weight_kg ASC LIMIT 1"),
    }
    return {
        "garmin_personal_records": garmin_prs,
        "activity_bests": by_type,
        "wellness_bests": {k: v for k, v in wellness.items() if v},
    }
