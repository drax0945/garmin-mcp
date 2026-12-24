import sqlite3

import pytest

from garmin_mcp import analytics as an
from garmin_mcp import db
from garmin_mcp.sync import activity_row, daily_row, sleep_row, weight_row


def test_extractors_tolerate_missing_and_sentinel_values():
    d = daily_row({"calendarDate": "2026-01-01", "averageStressLevel": -1, "totalSteps": 1234})
    assert d["avg_stress"] is None and d["steps"] == 1234 and d["resting_hr"] is None

    a = activity_row({"activityId": 1, "startTimeLocal": "2026-01-01 07:00:00", "averageSpeed": 0})
    assert a["date"] == "2026-01-01" and a["avg_pace_min_per_km"] is None and a["activity_type"] is None

    w = weight_row({"calendarDate": "2026-01-01", "weight": 75500})
    assert w["weight_kg"] == pytest.approx(75.5)

    s = sleep_row({"calendarDate": "2026-01-01", "values": {"totalSleepTimeInSeconds": 27000}})
    assert s["sleep_hours"] == pytest.approx(7.5)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM activities",
        "DROP TABLE daily",
        "INSERT INTO daily(date, raw) VALUES ('x', '{}')",
        "ATTACH DATABASE '/tmp/x.db' AS x",
        "PRAGMA journal_mode=DELETE",
    ],
)
def test_run_sql_refuses_writes(demo_db, sql):
    with pytest.raises(sqlite3.DatabaseError):
        db.run_readonly_query(demo_db, sql)


def test_run_sql_allows_selects_and_ctes(demo_db):
    r = db.run_readonly_query(
        demo_db,
        "WITH w AS (SELECT strftime('%Y-%m', date) m, SUM(distance_km) km FROM activities GROUP BY m) "
        "SELECT * FROM w ORDER BY m",
    )
    assert r["columns"] == ["m", "km"] and r["row_count"] > 3


def test_weekly_volume_fills_zero_weeks(demo_db):
    conn = db.connect(demo_db)
    df = an.metric_series(conn, "distance_km", "2000-01-03", "2000-02-27", "week")
    assert len(df) == 8 and (df["value"] == 0).all()


def test_trend_reads_polarity(demo_db):
    # Demo data has resting HR falling and HRV rising: both are improvements.
    conn = db.connect(demo_db)
    start, end = an.default_range(None, None, days=200)
    for metric in ("resting_hr", "hrv"):
        t = an.trend_summary(an.metric_series(conn, metric, start, end, "week"), metric, "week")
        assert t["verdict"] == "improving", (metric, t)


def test_pace_is_time_weighted(demo_db):
    conn = db.connect(demo_db)
    start, end = an.default_range(None, None, days=200)
    stats = an.period_stats(conn, "pace_min_per_km", start, end, "running")
    mins, km = conn.execute(
        "SELECT SUM(duration_min), SUM(distance_km) FROM activities WHERE activity_type LIKE '%running%' "
        "AND date BETWEEN ? AND ?",
        (start, end),
    ).fetchone()
    assert stats["value"] == pytest.approx(mins / km, abs=1e-3)


def test_trend_noise_without_slope_is_stable():
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(0)
    df = pd.DataFrame(
        {"period": pd.date_range("2026-01-05", periods=30, freq="W-MON"), "value": 55 + rng.normal(0, 1.5, 30), "n": 7}
    )
    assert an.trend_summary(df, "resting_hr", "week")["verdict"] == "stable"


def test_partial_period_flag():
    assert an.last_period_is_partial("2026-12-24", "week")  # a Thursday
    assert not an.last_period_is_partial("2026-12-27", "week")  # a Sunday
    assert not an.last_period_is_partial("2026-12-24", "day")
