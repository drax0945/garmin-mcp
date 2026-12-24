import json

import pytest
from mcp import Client
from mcp.client.extension import ClientExtension

from garmin_mcp.server import mcp

pytestmark = pytest.mark.anyio


class AppsCapableClient(ClientExtension):
    """Advertises MCP Apps support the way Claude Desktop does."""

    identifier = "io.modelcontextprotocol/ui"

    def settings(self):
        return {"mimeTypes": ["text/html;profile=mcp-app"]}


async def test_dashboard_tool_and_page_are_advertised():
    async with Client(mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["show_dashboard"].meta["ui"]["resourceUri"] == "ui://garmin/dashboard.html"
        assert tools["dashboard_data"].meta["ui"]["visibility"] == ["app"]
        page = await client.read_resource("ui://garmin/dashboard.html")
        html = page.contents[0]
        assert html.mime_type == "text/html;profile=mcp-app"
        assert "ui/initialize" in html.text and "dashboard_data" in html.text


async def test_apps_client_gets_text_only(demo_db):
    async with Client(mcp, extensions=[AppsCapableClient()]) as client:
        r = await client.call_tool("show_dashboard", {"date_range": "6m", "activity_type": "running"})
    assert not r.is_error
    assert [c.type for c in r.content] == ["text"]
    assert "running activities" in r.content[0].text and "interactive dashboard is shown" in r.content[0].text


async def test_plain_client_gets_overview_image(demo_db):
    async with Client(mcp) as client:
        r = await client.call_tool("show_dashboard", {})
    assert not r.is_error
    assert [c.type for c in r.content] == ["text", "image"]
    assert r.content[1].mime_type == "image/png"


async def test_dashboard_data_feeds_the_page(demo_db):
    async with Client(mcp) as client:
        r = await client.call_tool("dashboard_data", {})
    d = r.structured_content
    assert len(d["days"]["date"]) == 200
    assert {"steps", "resting_hr", "sleep_hours", "hrv", "weight_kg", "vo2max"} <= set(d["days"])
    assert len(d["activities"]["id"]) == len(d["activities"]["date"]) > 50
    assert d["demo"] is True and d["records"]
    json.dumps(d)  # must be plain JSON for postMessage
