"""Background sync: full-history backfill, the one-syncer lock, and status reporting."""

from datetime import date, timedelta

import pytest
from garminconnect import GarminConnectTooManyRequestsError
from mcp import Client

from garmin_mcp import autosync, db
from garmin_mcp.server import mcp
from garmin_mcp.sync import backfill, history_start


class FakeGarmin:
    """Answers the endpoints sync/backfill use with one row per day; can be told to fail."""

    def __init__(self, oldest="2019-03-02", activities=45, rate_limit_after=None, fail_on=()):
        self.oldest, self.activities = oldest, activities
        self.rate_limit_after, self.fail_on = rate_limit_after, set(fail_on)
        self.calls: list[tuple[str, str, str]] = []

    def _days(self, name, s, e):
        if self.rate_limit_after is not None and len(self.calls) >= self.rate_limit_after:
            raise GarminConnectTooManyRequestsError("429")
        self.calls.append((name, s, e))
        if s in self.fail_on:
            raise ValueError("bad window")
        d, end = date.fromisoformat(s), date.fromisoformat(e)
        out = []
        while d <= end:
            out.append(d.isoformat())
            d += timedelta(days=1)
        return out

    def get_daily_summaries(self, s, e):
        return [{"calendarDate": d, "totalSteps": 8000} for d in self._days("daily", s, e)]

    def count_activities(self):
        return self.activities

    def get_activities(self, start=0, limit=20):
        assert start == max(0, self.activities - 20)
        newer = f"{int(self.oldest[:4]) + 1}{self.oldest[4:]}"
        return [{"startTimeLocal": f"{newer} 07:00:00"}, {"startTimeLocal": f"{self.oldest} 08:15:00"}]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_DB", str(tmp_path / "g.db"))
    monkeypatch.setenv("GARMIN_TOKENSTORE", str(tmp_path / "tokens"))
    c = db.connect(tmp_path / "g.db")
    db.update_state(c, "daily", start="2026-06-01", end="2026-12-24")  # as left by a first sync
    yield c
    c.close()


def test_history_start_is_the_oldest_activity():
    assert history_start(FakeGarmin(oldest="2019-03-02")) == date(2019, 3, 2)
    assert history_start(FakeGarmin(activities=0)) is None


def test_backfill_walks_back_to_the_floor(conn):
    g = FakeGarmin()
    r = backfill(g, conn, floor=date(2026, 1, 1), datasets=["daily"], pause=0, log=lambda _m: None)
    assert r["done"] and not r["rate_limited"]
    assert g.calls[0][2] == "2026-05-31"  # newest gap first
    assert g.calls[-1][1] == "2026-01-01"
    assert all(date.fromisoformat(e) - date.fromisoformat(s) < timedelta(days=28) for _, s, e in g.calls)
    assert db.get_state(conn, "daily")["earliest"] == "2026-01-01"
    assert db.get_state(conn, "daily")["synced_through"] == "2026-12-24"  # newest end untouched
    assert tuple(conn.execute("SELECT MIN(date), COUNT(*) FROM daily").fetchone()) == ("2026-01-01", 151)
    # nothing left to do: a second run makes no requests
    g2 = FakeGarmin()
    assert backfill(g2, conn, floor=date(2026, 1, 1), datasets=["daily"], pause=0, log=lambda _m: None)["done"]
    assert g2.calls == []


def test_rate_limit_keeps_progress_and_resumes(conn):
    r = backfill(FakeGarmin(rate_limit_after=2), conn, floor=date(2026, 1, 1), datasets=["daily"], pause=0, log=lambda _m: None)
    assert r["rate_limited"] and not r["done"]
    stopped_at = db.get_state(conn, "daily")["earliest"]
    assert "2026-01-01" < stopped_at < "2026-06-01"
    g = FakeGarmin()
    assert backfill(g, conn, floor=date(2026, 1, 1), datasets=["daily"], pause=0, log=lambda _m: None)["done"]
    assert g.calls[0][2] == (date.fromisoformat(stopped_at) - timedelta(days=1)).isoformat()


def test_a_window_that_keeps_failing_is_skipped_after_three_tries(conn):
    bad = "2026-04-06"  # second 28-day chunk back from 2026-05-31
    for attempt in (1, 2):
        r = backfill(FakeGarmin(fail_on=[bad]), conn, floor=date(2026, 1, 1), datasets=["daily"], pause=0, log=lambda _m: None)
        assert not r["done"] and "will retry" in r["datasets"]["daily"]["error"]
    r = backfill(FakeGarmin(fail_on=[bad]), conn, floor=date(2026, 1, 1), datasets=["daily"], pause=0, log=lambda _m: None)
    assert r["done"] and r["datasets"]["daily"]["skipped_windows"][0].startswith(bad)


def test_deadline_stops_backfill_without_requests(conn):
    g = FakeGarmin()
    r = backfill(g, conn, floor=date(2026, 1, 1), datasets=["daily"], deadline=0, pause=0, log=lambda _m: None)
    assert not r["done"] and g.calls == []


def test_only_one_process_syncs_at_a_time(tmp_path):
    path = tmp_path / "g.db"
    with autosync.sync_lock(path) as first:
        with autosync.sync_lock(path) as second:
            assert first and not second
    with autosync.sync_lock(path) as again:
        assert again


def test_history_start_is_cached(conn):
    g = FakeGarmin(oldest="2019-03-02")
    assert autosync.ensure_history_start(g, conn) == date(2019, 3, 2)
    g.oldest = "2015-01-01"  # cached for a week, so not asked again
    assert autosync.ensure_history_start(g, conn) == date(2019, 3, 2)
    assert autosync.ensure_history_start(g, conn, force=True) == date(2015, 1, 1)


def test_status_reports_history_progress(conn, tmp_path):
    from garmin_mcp.sync import RANGE_DATASETS

    for n in RANGE_DATASETS:
        db.update_state(conn, n, start="2026-06-01", end="2026-12-24")
    db.set_meta(conn, "history_start", "2025-12-24")
    st = autosync.status(conn)
    assert st["synced_through"] == "2026-12-24" and st["history_loaded_from"] == "2026-06-01"
    assert st["history_pct"] == 56.4 and not st["history_complete"]  # 159 of 365 days still to load
    assert not st["logged_in"] and not st["syncing_now"]
    for n in RANGE_DATASETS:
        db.update_state(conn, n, start="2025-12-24")
    assert autosync.status(conn)["history_complete"]


def test_run_once_leaves_demo_databases_alone(demo_db):
    assert "demo database" in autosync.run_once()["skipped"]


def test_run_once_needs_a_login(tmp_path, monkeypatch):
    from garmin_mcp.client import NotLoggedInError

    monkeypatch.setenv("GARMIN_MCP_DB", str(tmp_path / "g.db"))
    monkeypatch.setenv("GARMIN_TOKENSTORE", str(tmp_path / "none"))
    with pytest.raises(NotLoggedInError):
        autosync.run_once()


@pytest.mark.anyio
async def test_overview_and_dashboard_report_sync_status(demo_db):
    async with Client(mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["dashboard_status"].meta["ui"]["visibility"] == ["app"]
        overview = (await client.call_tool("data_overview", {})).structured_content
        status = (await client.call_tool("dashboard_status", {})).structured_content
    assert overview["auto_sync"]["demo"] and not overview["auto_sync"]["enabled"]
    assert status["fingerprint"].count("|") == 3


class FullFakeGarmin(FakeGarmin):
    """Every endpoint a full sync touches; only daily summaries carry data."""

    def get_activities_by_date(self, s, e, sortorder="asc"):
        self._days("activities", s, e)
        return []

    def get_sleep_daily(self, s, e):
        self._days("sleep", s, e)
        return []

    def get_sleep_scores_daily(self, s, e):
        return []

    def get_hrv_data_range(self, s, e):
        self._days("hrv", s, e)
        return {"hrvSummaries": []}

    def get_body_composition(self, s, e):
        self._days("weight", s, e)
        return {"dateWeightList": []}

    def get_max_metrics_range(self, s, e):
        self._days("vo2max", s, e)
        return []

    def get_training_readiness_range(self, s, e):
        self._days("training_readiness", s, e)
        return []

    def get_personal_record(self):
        return []


def test_run_once_syncs_recent_days_then_all_history(tmp_path, monkeypatch):
    import garmin_mcp.client
    import garmin_mcp.sync as sync_mod

    monkeypatch.setenv("GARMIN_MCP_DB", str(tmp_path / "g.db"))
    monkeypatch.setattr(sync_mod, "PAUSE_S", 0)
    monkeypatch.setattr(sync_mod, "BACKFILL_PAUSE_S", 0)
    monkeypatch.setattr(sync_mod.backfill, "__kwdefaults__", {**sync_mod.backfill.__kwdefaults__, "pause": 0})
    fake = FullFakeGarmin(oldest="2023-02-10")
    monkeypatch.setattr(garmin_mcp.client, "get_client", lambda: fake)

    r = autosync.run_once()
    assert not r["rate_limited"] and r["history_done"] and not r["errors"]
    first_daily = next(c for c in fake.calls if c[0] == "daily")
    assert first_daily[2] > "2025"  # recent days come first, history after
    conn = db.connect(tmp_path / "g.db")
    assert conn.execute("SELECT MIN(date) FROM daily").fetchone()[0] == "2023-02-10"
    st = autosync.status(conn)
    assert st["history_complete"] and st["history_pct"] == 100 and st["last_status"] == "ok"
