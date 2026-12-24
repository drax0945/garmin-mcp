import json

import pytest
from mcp import Client

from garmin_mcp.server import mcp

pytestmark = pytest.mark.anyio


def _payload(result):
    assert not result.is_error, result.content
    texts = [c.text for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    return json.loads(texts[0]) if texts else None, images


async def test_tools_listed():
    async with Client(mcp) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert {
        "sync_garmin", "data_overview", "list_activities", "get_activity", "query_metric", "run_sql",
        "analyze_trend", "compare_periods", "personal_records", "plot_metrics",
        "plot_activity_calendar", "plot_activity_breakdown",
    } <= names


async def test_query_and_trend_tools(demo_db):
    async with Client(mcp) as client:
        overview, _ = _payload(await client.call_tool("data_overview", {}))
        assert overview["activities"]["rows"] > 50 and overview["metrics"]

        acts, _ = _payload(await client.call_tool("list_activities", {"activity_type": "running", "limit": 5}))
        assert len(acts["activities"]) == 5 and acts["summary"]["total_km"] > 0
        one, _ = _payload(await client.call_tool("get_activity", {"activity_id": acts["activities"][0]["activity_id"]}))
        assert one["activity_type"] == "running"

        q, _ = _payload(await client.call_tool("query_metric", {"metric": "steps", "period": "month"}))
        assert q["series"] and q["unit"] == "steps/day"

        t, _ = _payload(await client.call_tool("analyze_trend", {"metric": "distance_km", "activity_type": "running"}))
        assert "current_active_streak_periods" in t

        sql, _ = _payload(await client.call_tool("run_sql", {"sql": "SELECT COUNT(*) AS n FROM sleep"}))
        assert sql["rows"][0][0] == 200

        bad, _ = _payload(await client.call_tool("run_sql", {"sql": "DELETE FROM sleep"}))
        assert "error" in bad

        recs, _ = _payload(await client.call_tool("personal_records", {}))
        assert recs["garmin_personal_records"][0]["time"] == "23:15"


async def test_chart_tools_return_png(demo_db):
    async with Client(mcp) as client:
        for name, args in [
            ("plot_metrics", {"metrics": ["distance_km", "resting_hr", "sleep_hours", "hrv"], "activity_type": "running"}),
            ("plot_activity_calendar", {"metric": "duration_hours", "days": 200}),
            ("plot_activity_breakdown", {"measure": "hours"}),
            ("compare_periods", {"metric": "distance_km", "a_start": "2026-10-01", "a_end": "2026-10-31",
                                 "b_start": "2026-11-01", "b_end": "2026-11-30", "chart": True}),
        ]:
            data, images = _payload(await client.call_tool(name, args))
            assert images and images[0].mime_type == "image/png", name
            assert data["chart_path"].endswith(".png")
