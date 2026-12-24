"""Interactive all-stats dashboard rendered inside Claude, as an MCP App.

`show_dashboard` is bound to a `ui://` HTML page. Hosts that support MCP Apps (Claude
Desktop's chat) render the page in the conversation; the page then fetches the data
through `dashboard_data`, a tool only the page can call, so the full history never
enters the model's context. Hosts without MCP Apps (Claude Code) get a text summary
and a static all-stats PNG instead.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.apps import Apps, client_supports_apps
from mcp.server.mcpserver import Context, Image
from pydantic import Field

from . import analytics as an
from . import charts, db
from .config import get_settings

UI_URI = "ui://garmin/dashboard.html"
_HTML = Path(__file__).with_name("dashboard_app.html")

RANGE_DAYS = {"30d": 30, "90d": 90, "6m": 182, "1y": 365}
RangeArg = Literal["30d", "90d", "6m", "1y", "all"]

apps = Apps()

# ---------------------------------------------------------------- data for the page

# Per-day wellness values. (name, SQL returning date + value)
_DAY_SERIES: list[tuple[str, str]] = [
    ("steps", "SELECT date, steps FROM daily"),
    ("resting_hr", "SELECT date, resting_hr FROM daily WHERE resting_hr > 0"),
    ("stress", "SELECT date, avg_stress FROM daily"),
    ("body_battery", "SELECT date, body_battery_high FROM daily"),
    (
        "intensity_min",
        "SELECT date, COALESCE(moderate_intensity_min,0) + 2*COALESCE(vigorous_intensity_min,0) FROM daily "
        "WHERE moderate_intensity_min IS NOT NULL OR vigorous_intensity_min IS NOT NULL",
    ),
    ("sleep_hours", "SELECT date, sleep_hours FROM sleep WHERE sleep_hours > 0"),
    ("sleep_score", "SELECT date, sleep_score FROM sleep"),
    ("hrv", "SELECT date, last_night_avg FROM hrv"),
    ("weight_kg", "SELECT date, weight_kg FROM weight"),
    ("vo2max", "SELECT date, vo2max FROM vo2max WHERE sport = 'running'"),
    ("readiness", "SELECT date, score FROM training_readiness"),
]


def _r(v: Any, digits: int = 2) -> Any:
    return round(v, digits) if isinstance(v, float) else v


def collect(conn: sqlite3.Connection) -> dict[str, Any]:
    """Everything the page needs, in compact column form. Filtering happens in the page."""
    from .demo import is_demo

    days: dict[str, dict[str, Any]] = {}
    present: list[str] = []
    for name, sql in _DAY_SERIES:
        n = 0
        for d, v in conn.execute(sql):
            if d and v is not None:
                days.setdefault(d, {})[name] = _r(v)
                n += 1
        if n:
            present.append(name)
    dates = sorted(days)

    acts = conn.execute(
        "SELECT activity_id, date, start_time_local, activity_type, name, distance_km, duration_min, "
        "avg_hr, elevation_gain_m, training_load FROM activities WHERE date IS NOT NULL ORDER BY start_time_local"
    ).fetchall()
    act_cols = ["id", "date", "start", "type", "name", "km", "min", "hr", "elev", "load"]

    recs = an.records(conn)
    return {
        "sync": sync_info(conn),
        "generated": datetime.now().isoformat(timespec="minutes"),
        "today": date.today().isoformat(),
        "demo": is_demo(conn),
        "days": {"date": dates, **{m: [days[d].get(m) for d in dates] for m in present}},
        "activities": {c: [_r(row[i]) for row in acts] for i, c in enumerate(act_cols)},
        "records": recs["garmin_personal_records"],
        "bests": recs["activity_bests"],
        "wellness_bests": recs["wellness_bests"],
    }


def sync_info(conn: sqlite3.Connection) -> dict[str, Any]:
    """Auto-sync status plus a fingerprint of the data, so the page can tell when new data landed."""
    from .autosync import status

    parts = [
        conn.execute(f"SELECT COUNT(*), MIN(date), MAX(date) FROM {t}").fetchone()
        for t in ("activities", "daily", "sleep", "hrv")
    ]
    return {**status(conn), "fingerprint": "|".join(":".join(str(x) for x in p) for p in parts)}


# ---------------------------------------------------------------- summary + fallback image


def _window(conn: sqlite3.Connection, date_range: str) -> tuple[str, str]:
    row = conn.execute(
        "SELECT MIN(d), MAX(d) FROM (SELECT MIN(date) d FROM daily UNION ALL SELECT MAX(date) FROM daily "
        "UNION ALL SELECT MIN(date) FROM activities UNION ALL SELECT MAX(date) FROM activities)"
    ).fetchone()
    lo, hi = row if row and row[1] else (None, date.today().isoformat())
    end = date.fromisoformat(hi)
    if date_range == "all":
        return (lo or hi), hi
    return (end - timedelta(days=RANGE_DAYS[date_range] - 1)).isoformat(), hi


def _fmt_delta(cur: float | None, prev: float | None, digits: int = 1) -> str:
    if cur is None or prev is None:
        return ""
    d = cur - prev
    return f" ({'+' if d >= 0 else '−'}{abs(d):.{digits}f})"


def summary_text(conn: sqlite3.Connection, start: str, end: str, activity_type: str | None) -> str:
    """A few headline numbers, current window vs the equal window before, for the model to talk about."""
    length = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    p_end = date.fromisoformat(start) - timedelta(days=1)
    p_start = (p_end - timedelta(days=length - 1)).isoformat()
    p_end_s = p_end.isoformat()

    def val(metric: str, s: str, e: str) -> float | None:
        m = an.get_metric(metric)
        st = an.period_stats(conn, metric, s, e, activity_type if m.activity else None)
        return st.get("total") if m.agg in ("sum", "count") else st.get("value")

    parts = []
    acts = val("activity_count", start, end)
    km = val("distance_km", start, end)
    hrs = val("duration_hours", start, end)
    label = f" {activity_type}" if activity_type else ""
    if acts:
        parts.append(
            f"{int(acts)}{label} activities, {km:.0f} km, {hrs:.1f} h"
            f" (previous {length} days: {int(val('activity_count', p_start, p_end_s) or 0)} activities, "
            f"{(val('distance_km', p_start, p_end_s) or 0):.0f} km)"
        )
    for metric, unit, digits in (("resting_hr", "bpm", 1), ("hrv", "ms", 0), ("sleep_hours", "h", 1), ("steps", "steps/day", 0)):
        cur = val(metric, start, end)
        if cur is not None:
            parts.append(f"{an.get_metric(metric).label} {cur:.{digits}f} {unit}{_fmt_delta(cur, val(metric, p_start, p_end_s), digits)}")
    if not parts:
        return f"No Garmin data between {start} and {end}. Run a sync first."
    return f"{start} → {end}: " + "; ".join(parts) + "."


OVERVIEW_METRICS = [
    "distance_km", "duration_hours", "resting_hr", "hrv", "sleep_hours",
    "steps", "body_battery_high", "stress", "weight_kg", "vo2max",
]


def overview_png(
    conn: sqlite3.Connection, start: str, end: str, period: an.Period, activity_type: str | None
) -> tuple[bytes, Path] | None:
    panels = []
    for metric in OVERVIEW_METRICS:
        m = an.get_metric(metric)
        at = activity_type if m.activity else None
        df = an.metric_series(conn, metric, start, end, period, at)
        if int(df["n"].sum()) == 0:
            continue
        panels.append((metric, df, m.label + (f" · {at}" if at else "")))
    if not panels:
        return None
    from .demo import is_demo

    charts.CAPTION = "Synthetic demo data (garmin-mcp demo), not real Garmin history" if is_demo(conn) else None
    path = get_settings().charts_dir / f"overview-{datetime.now():%Y%m%d-%H%M%S}.png"
    png = charts.metrics_chart(panels, period, "light", path, title=f"Garmin overview, {start} → {end}")
    return png, path


# ---------------------------------------------------------------- the tool + page


@apps.tool(resource_uri=UI_URI, title="Garmin dashboard", structured_output=False)
def show_dashboard(
    ctx: Context,
    date_range: Annotated[RangeArg, Field(description="Initial date range shown")] = "90d",
    group_by: Annotated[Literal["day", "week", "month"], Field(description="Initial bucket size")] = "week",
    activity_type: Annotated[
        str | None, Field(description="Initial activity filter, e.g. running or cycling")
    ] = None,
) -> list[Any]:
    """Open an interactive dashboard of ALL Garmin stats (training volume, year calendar, activity mix,
    resting HR, HRV, sleep, steps, Body Battery, stress, weight, VO2 max, records) with range,
    grouping and activity filters. Renders inside Claude where MCP Apps are supported; elsewhere it
    returns a summary and a static overview image."""
    conn = db.connect(get_settings().db_path)
    try:
        start, end = _window(conn, date_range)
        text = summary_text(conn, start, end, activity_type)
        if client_supports_apps(ctx):
            return [text + " The interactive dashboard is shown to the user."]
        out = overview_png(conn, start, end, "day" if date_range == "30d" else group_by, activity_type)
    finally:
        conn.close()
    if not out:
        return [text]
    png, path = out
    return [text + f" (This client can't show the interactive dashboard; static overview saved to {path}.)",
            Image(data=png, format="png")]


apps.add_html_resource(
    UI_URI,
    _HTML.read_text(encoding="utf-8"),
    name="garmin-dashboard",
    title="Garmin dashboard",
    description="Interactive dashboard of Garmin fitness history",
    prefers_border=False,
)
