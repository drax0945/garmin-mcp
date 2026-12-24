import pytest

from garmin_mcp.demo import seed


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def demo_db(tmp_path, monkeypatch):
    path = tmp_path / "demo.db"
    monkeypatch.setenv("GARMIN_MCP_DB", str(path))
    monkeypatch.setenv("GARMIN_MCP_CHARTS", str(tmp_path / "charts"))
    seed(path, days=200)
    return path
