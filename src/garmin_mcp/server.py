"""MCP server: query, trend and visualize your Garmin history from a local SQLite cache.

Reads always hit the local cache (fast, no rate limits). Only `sync_garmin` talks to
Garmin Connect.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from . import analytics as an
from . import charts, db
from .config import get_settings
from .dashboard import apps, collect
from .sync import ALL_DATASETS

INSTRUCTIONS = """\
Garmin fitness history, cached locally in SQLite.
Start with `data_overview` to see what is synced and which metrics exist.
Use `query_metric` / `analyze_trend` / `compare_periods` for named metrics, `list_activities`
for workouts, `personal_records` for bests, and `run_sql` for anything else (read-only;
every table has a `raw` JSON column usable with json_extract). Chart tools return a PNG.
For an overall picture of all stats, use `show_dashboard`: an interactive dashboard where the client
supports MCP Apps, otherwise a summary plus an overview image.
The cache syncs itself in the background (recent days every ~15 minutes, plus the account's full
history back to the first activity), so there is normally no need to call `sync_garmin`;
`data_overview` reports sync status under `auto_sync`. Call `sync_garmin` only when the user wants
data from the last few minutes. Dates are YYYY-MM-DD.
"""

# Extensions are applied when the server is built, so the dashboard tool is registered on `apps` first.
mcp = MCPServer("garmin-fitness", instructions=INSTRUCTIONS, version="0.1.0", extensions=[apps])

PeriodArg = Annotated[
    Literal["day", "week", "month", "quarter", "year"], Field(description="Bucket size for aggregation")
]
DateArg = Annotated[str | None, Field(description="YYYY-MM-DD; defaults depend on the tool")]
ThemeArg = Annotated[Literal["light", "dark"], Field(description="Chart colour theme")]


def _conn():
    return db.connect(get_settings().db_path)


def _chart_path(stem: str):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return get_settings().charts_dir / f"{stem}-{stamp}.png"


def _set_caption(conn) -> None:
    from .demo import is_demo

    charts.CAPTION = "Synthetic demo data (garmin-mcp demo), not real Garmin history" if is_demo(conn) else None


def _parse_date(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


# ---------------------------------------------------------------- sync & overview


@mcp.tool()
def sync_garmin(
    since: Annotated[
        str | None,
        Field(description="Re-fetch from this date (YYYY-MM-DD) up to today. Omit for an incremental sync."),
    ] = None,
    datasets: Annotated[
        list[str] | None,
        Field(description=f"Subset of: {', '.join(ALL_DATASETS)}. Omit for all."),
    ] = None,
) -> dict[str, Any]:
    """Pull the newest data from Garmin Connect right now.

    Usually unnecessary: the server syncs recent days every ~15 minutes and loads the full history in
    the background on its own. Use this when the user wants something they recorded minutes ago.
    Incremental by default (re-fetches the last few days because Garmin fills some values late).
    """
    from . import autosync
    from .client import NotLoggedInError, get_client
    from .sync import sync

    s = get_settings()
    with autosync.sync_lock(s.db_path) as got:
        conn = _conn()
        try:
            if not got:
                return {
                    "status": "A background sync is running right now; it fetches recent days first, then older history.",
                    "auto_sync": autosync.status(conn),
                }
            try:
                client = get_client()
            except NotLoggedInError as e:
                return {"error": str(e)}
            report = sync(client, conn, since=_parse_date(since), datasets=datasets, log=lambda _m: None)
        finally:
            conn.close()
    if autosync.WORKER:  # carry on with any older history in the background
        autosync.WORKER.trigger()
    return report


@mcp.tool()
def data_overview() -> dict[str, Any]:
    """What is in the local cache: tables, columns, row counts, date coverage, last sync,
    activity types, and the catalog of named metrics usable with the trend/chart tools."""
    conn = _conn()
    try:
        info = db.describe(conn)
    finally:
        conn.close()
    info["metrics"] = an.metric_catalog()
    info["db_path"] = str(get_settings().db_path)
    conn = _conn()
    try:
        from .autosync import status

        info["auto_sync"] = status(conn)
    finally:
        conn.close()
    return info


# ---------------------------------------------------------------- query


@mcp.tool()
def list_activities(
    start_date: DateArg = None,
    end_date: DateArg = None,
    activity_type: Annotated[
        str | None, Field(description="Substring of Garmin's type key, e.g. running, cycling, strength, swim")
    ] = None,
    min_distance_km: float | None = None,
    name_contains: str | None = None,
    sort_by: Literal["date", "distance_km", "duration_min", "avg_pace_min_per_km", "training_load", "elevation_gain_m"] = "date",
    descending: bool = True,
    limit: Annotated[int, Field(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """List workouts with filters. Defaults to the last 90 days, newest first."""
    start, end = an.default_range(start_date, end_date, days=90)
    where, params = ["date BETWEEN ? AND ?"], [start, end]
    if activity_type:
        where.append("activity_type LIKE ?")
        params.append(f"%{activity_type.lower()}%")
    if min_distance_km is not None:
        where.append("distance_km >= ?")
        params.append(min_distance_km)
    if name_contains:
        where.append("name LIKE ?")
        params.append(f"%{name_contains}%")
    order = "start_time_local" if sort_by == "date" else sort_by
    sql = (
        "SELECT activity_id, start_time_local, activity_type, name, ROUND(distance_km, 2) AS distance_km, "
        "ROUND(duration_min, 1) AS duration_min, ROUND(avg_pace_min_per_km, 2) AS avg_pace_min_per_km, "
        "avg_hr, max_hr, ROUND(elevation_gain_m) AS elevation_gain_m, ROUND(training_load) AS training_load, "
        "aerobic_te, calories "
        f"FROM activities WHERE {' AND '.join(where)} "
        f"ORDER BY {order} {'DESC' if descending else 'ASC'} NULLS LAST LIMIT ?"
    )
    params.append(limit)
    conn = _conn()
    try:
        rows = [dict(r) for r in conn.execute(sql, params)]
        summary = conn.execute(
            "SELECT COUNT(*) AS activities, ROUND(SUM(distance_km), 1) AS total_km, "
            f"ROUND(SUM(duration_min) / 60.0, 1) AS total_hours FROM activities WHERE {' AND '.join(where)}",
            params[:-1],
        ).fetchone()
    finally:
        conn.close()
    return {"range": [start, end], "summary": dict(summary), "activities": rows}


@mcp.tool()
def get_activity(
    activity_id: int,
    include_raw: Annotated[bool, Field(description="Include Garmin's full JSON for this activity")] = False,
) -> dict[str, Any]:
    """Full detail for one activity from the cache."""
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM activities WHERE activity_id = ?", (activity_id,)).fetchone()
    finally:
        conn.close()
    if not r:
        return {"error": f"Activity {activity_id} is not in the local cache. Try sync_garmin."}
    out = dict(r)
    raw = json.loads(out.pop("raw"))
    if include_raw:
        out["raw"] = raw
    return out


@mcp.tool()
def query_metric(
    metric: Annotated[str, Field(description="A metric name from data_overview().metrics, e.g. resting_hr, steps, distance_km")],
    start_date: DateArg = None,
    end_date: DateArg = None,
    period: PeriodArg = "week",
    activity_type: Annotated[str | None, Field(description="Only for activity metrics, e.g. running")] = None,
) -> dict[str, Any]:
    """Time series of a named metric bucketed by period (defaults: last 180 days, weekly)."""
    start, end = an.default_range(start_date, end_date, days=180)
    m = an.get_metric(metric)
    conn = _conn()
    try:
        df = an.metric_series(conn, metric, start, end, period, activity_type)
    finally:
        conn.close()
    return {
        "metric": m.name,
        "label": m.label,
        "unit": m.unit,
        "combine": m.agg,
        "activity_type": activity_type,
        "range": [start, end],
        "period": period,
        "last_period_partial": an.last_period_is_partial(end, period),
        "series": an.series_to_records(df, period),
    }


@mcp.tool()
def run_sql(
    sql: Annotated[str, Field(description="One read-only SELECT (CTEs allowed). Tables: see data_overview.")],
    max_rows: Annotated[int, Field(ge=1, le=2000)] = 200,
) -> dict[str, Any]:
    """Ad-hoc read-only SQL over the cache. Writes, ATTACH and PRAGMA are blocked.

    Tips: dates are 'YYYY-MM-DD' text, so strftime('%Y-%m', date) groups by month; Garmin fields
    without a column are in `raw`, e.g. json_extract(raw, '$.averageRunningCadenceInStepsPerMinute').
    """
    try:
        return db.run_readonly_query(get_settings().db_path, sql, max_rows=max_rows)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- trends & records


@mcp.tool()
def analyze_trend(
    metric: str,
    start_date: DateArg = None,
    end_date: DateArg = None,
    period: PeriodArg = "week",
    activity_type: str | None = None,
) -> dict[str, Any]:
    """Is a metric improving? Slope, % change over the range, recent vs previous periods,
    best/worst period, variability and (for activity volume) active streaks.
    Defaults: last 180 days, weekly."""
    start, end = an.default_range(start_date, end_date, days=180)
    conn = _conn()
    try:
        df = an.metric_series(conn, metric, start, end, period, activity_type)
    finally:
        conn.close()
    out = an.trend_summary(df, metric, period)
    out.update(
        {
            "range": [start, end],
            "activity_type": activity_type,
            "last_period_partial": an.last_period_is_partial(end, period),
        }
    )
    return out


@mcp.tool(structured_output=False)  # returns text + image blocks
def compare_periods(
    metric: str,
    a_start: str,
    a_end: str,
    b_start: str,
    b_end: str,
    activity_type: str | None = None,
    chart: Annotated[bool, Field(description="Also return an overlay chart of the two periods")] = False,
    theme: ThemeArg = "light",
) -> list[Any]:
    """Compare a metric between period A and period B (e.g. this month vs last month,
    this training block vs the same block last year). Volume metrics compare per-week rates."""
    conn = _conn()
    try:
        result = an.compare(conn, metric, (a_start, a_end), (b_start, b_end), activity_type)
        if not chart:
            return [result]
        da = an.metric_series(conn, metric, a_start, a_end, "day", activity_type)
        dbb = an.metric_series(conn, metric, b_start, b_end, "day", activity_type)
        _set_caption(conn)
    finally:
        conn.close()
    path = _chart_path(f"compare-{metric}")
    png = charts.comparison_chart(
        metric, da, dbb, charts.range_label(a_start, a_end), charts.range_label(b_start, b_end), theme, path
    )
    result["chart_path"] = str(path)
    return [result, Image(data=png, format="png")]


@mcp.tool()
def personal_records(
    activity_type: Annotated[str | None, Field(description="Limit computed bests to one type, e.g. running")] = None,
) -> dict[str, Any]:
    """Garmin's personal records plus bests computed from your history: longest/fastest
    efforts per activity type, biggest week, most steps, lowest resting HR, best sleep, peak VO2 max."""
    conn = _conn()
    try:
        return an.records(conn, activity_type)
    finally:
        conn.close()


# ---------------------------------------------------------------- visualize


@mcp.tool(structured_output=False)  # returns text + image blocks
def plot_metrics(
    metrics: Annotated[
        list[str], Field(description="1-6 metric names; each gets its own panel (no shared y-axis)", min_length=1, max_length=6)
    ],
    start_date: DateArg = None,
    end_date: DateArg = None,
    period: PeriodArg = "week",
    activity_type: Annotated[str | None, Field(description="Applied to activity metrics only")] = None,
    theme: ThemeArg = "light",
) -> list[Any]:
    """Chart one or more metrics over time as a PNG (small multiples, one panel per metric).
    Volume metrics draw as bars with a recent-average line; levels draw as a rolling-average line.
    Defaults: last 180 days, weekly. Also returns the plotted numbers as a table."""
    start, end = an.default_range(start_date, end_date, days=180)
    conn = _conn()
    panels, table = [], {}
    try:
        for name in metrics:
            m = an.get_metric(name)
            at = activity_type if m.activity else None
            df = an.metric_series(conn, name, start, end, period, at)
            title = m.label + (f" · {at}" if at else "")
            panels.append((name, df, title))
            table[name] = an.series_to_records(df, period)
        _set_caption(conn)
    finally:
        conn.close()
    path = _chart_path("metrics-" + "-".join(metrics))
    png = charts.metrics_chart(panels, period, theme, path)
    return [
        {"chart_path": str(path), "range": [start, end], "period": period, "data": table},
        Image(data=png, format="png"),
    ]


@mcp.tool(structured_output=False)  # returns text + image blocks
def plot_activity_calendar(
    metric: Annotated[
        str, Field(description="Daily value to shade: duration_hours, distance_km, activity_count, steps, intensity_minutes ...")
    ] = "duration_hours",
    end_date: DateArg = None,
    days: Annotated[int, Field(ge=28, le=730)] = 365,
    activity_type: str | None = None,
    theme: ThemeArg = "light",
) -> list[Any]:
    """Year-at-a-glance calendar heatmap (one cell per day, darker = more)."""
    end = _parse_date(end_date) or date.today()
    start = date.fromordinal(end.toordinal() - days + 1)
    m = an.get_metric(metric)
    at = activity_type if m.activity else None
    conn = _conn()
    try:
        df = an.metric_series(conn, metric, start.isoformat(), end.isoformat(), "day", at)
        _set_caption(conn)
    finally:
        conn.close()
    label = f"{m.label}{' · ' + at if at else ''}, last {days} days"
    path = _chart_path(f"calendar-{metric}")
    png = charts.calendar_heatmap(df, label, m.unit.split("/")[0], end, days, theme, path)
    active = int((df["value"].fillna(0) > 0).sum())
    return [{"chart_path": str(path), "active_days": active, "days": days}, Image(data=png, format="png")]


@mcp.tool(structured_output=False)  # returns text + image blocks
def plot_activity_breakdown(
    start_date: DateArg = None,
    end_date: DateArg = None,
    measure: Literal["hours", "count", "distance_km", "training_load"] = "hours",
    theme: ThemeArg = "light",
) -> list[Any]:
    """Where your training time goes: activity types ranked by hours, count, distance or load.
    Defaults to the last 90 days."""
    start, end = an.default_range(start_date, end_date, days=90)
    expr = {
        "hours": "SUM(duration_min) / 60.0",
        "count": "COUNT(*)",
        "distance_km": "SUM(distance_km)",
        "training_load": "SUM(training_load)",
    }[measure]
    conn = _conn()
    try:
        rows = [
            (r[0] or "unknown", float(r[1] or 0))
            for r in conn.execute(
                f"SELECT activity_type, {expr} FROM activities WHERE date BETWEEN ? AND ? GROUP BY activity_type",
                (start, end),
            )
        ]
        _set_caption(conn)
    finally:
        conn.close()
    if not rows:
        return [{"error": f"No activities between {start} and {end}."}]
    path = _chart_path(f"breakdown-{measure}")
    png = charts.breakdown_chart(rows, f"Activity mix, {start} → {end}", measure.replace("_", " "), theme, path)
    return [{"chart_path": str(path), "data": dict(sorted(rows, key=lambda r: -r[1]))}, Image(data=png, format="png")]


@mcp.tool(meta={"ui": {"visibility": ["app"]}}, structured_output=False)
def dashboard_status() -> CallToolResult:
    """Internal sync-status feed for the show_dashboard page. Not for direct use: call data_overview instead."""
    from .dashboard import sync_info

    conn = _conn()
    try:
        info = sync_info(conn)
    finally:
        conn.close()
    return CallToolResult(content=[TextContent(type="text", text=f"Sync status: {info.get('last_status') or 'never run'}.")], structured_content=info)


@mcp.tool(meta={"ui": {"visibility": ["app"]}}, structured_output=False)
def dashboard_data() -> CallToolResult:
    """Internal data feed for the show_dashboard page. Not for direct use: call show_dashboard instead."""
    conn = _conn()
    try:
        data = collect(conn)
    finally:
        conn.close()
    days, acts = len(data["days"]["date"]), len(data["activities"]["id"])
    return CallToolResult(
        content=[TextContent(type="text", text=f"Dashboard data: {days} days, {acts} activities.")],
        structured_content=data,
    )


# ---------------------------------------------------------------- prompts


@mcp.prompt()
def weekly_review() -> str:
    """Review the last week of training and recovery."""
    return (
        "Using the garmin-fitness tools: call data_overview, then sync_garmin if the newest data is older "
        "than yesterday. Summarise the last 7 days vs the previous 4 weeks: training volume by activity type, "
        "intensity minutes, resting HR, HRV, sleep and body battery. Use analyze_trend for each, flag anything "
        "declining, and finish with plot_metrics for distance_km, resting_hr, sleep_hours and hrv (period=day, last 35 days)."
    )


@mcp.prompt()
def training_block_report(start_date: str, end_date: str, activity_type: str = "running") -> str:
    """Assess a training block against the same length of time just before it."""
    return (
        f"Assess my {activity_type} training from {start_date} to {end_date}. Compare it with the equal-length "
        "period immediately before using compare_periods on distance_km, duration_hours, pace_min_per_km and "
        "training_load, then check resting_hr, hrv and vo2max trends with analyze_trend. Note new personal records "
        "in that window (personal_records), and show plot_metrics for the key metrics."
    )


def run() -> None:
    from .autosync import start_background

    start_background()
    mcp.run()
