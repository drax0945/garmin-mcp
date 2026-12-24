# garmin-mcp

An MCP server that lets Claude **query**, **trend** and **visualize** your Garmin Connect
fitness history: workouts, steps, resting HR, sleep, HRV, Body Battery, weight, VO2 max
and personal records.

## Approach

```
 Garmin Connect ──(garminconnect lib)──► sync ──► SQLite cache ──► MCP server ──► Claude
   (web API)        one login, tokens     incremental,  ~/.garmin-mcp/   query / trend /
                    in ~/.garminconnect   28-day chunks  garmin.db       chart tools
```

- **Data source.** Garmin's official Health/Activity APIs are only for approved business
  partners, so this uses [`garminconnect`](https://github.com/cyberjunky/python-garminconnect),
  the community library that calls the same endpoints as the Connect web app. You log in
  once from a terminal; after that only saved tokens are used. It is unofficial: Garmin
  can change or rate-limit it at any time.
- **Local cache first.** Everything is synced into SQLite, and every tool reads from there,
  so answers are fast, work offline and don't hammer Garmin. Each table has typed columns
  in friendly units (km, min, h, kg) **plus the untouched Garmin JSON in `raw`**, so any
  field without its own column is still reachable with `json_extract(raw, '$.field')`.
- **Syncs itself.** While Claude is open, the server syncs in the background every 15
  minutes. Each run first re-reads the last 3 days (Garmin fills in sleep and HRV late), then
  goes back in time toward your first activity until every year is cached. Requests go in
  28-day chunks with a pause between them, and progress is saved after each chunk, so
  quitting Claude or hitting Garmin's rate limit just means the next run picks up where this
  one stopped. A file lock keeps Claude Desktop and Claude Code from syncing at the same time.
- **Three tool families**, plus raw SQL for anything they don't cover:
  - *Query*: `list_activities`, `get_activity`, `query_metric`, `run_sql` (read-only)
  - *Trends & records*: `analyze_trend`, `compare_periods`, `personal_records`
  - *Visualize* (PNG returned inline, also saved to `~/.garmin-mcp/charts`):
    `plot_metrics`, `plot_activity_calendar`, `plot_activity_breakdown`,
    `compare_periods(chart=true)`
  - *Dashboard*: `show_dashboard`, an interactive view of every stat inside Claude (see below)
  - *Housekeeping*: `data_overview` (includes sync status), `sync_garmin` (sync right now;
    normally not needed)
  - *Prompts*: `weekly_review`, `training_block_report`

### What gets synced

| Table | From | Key columns |
|---|---|---|
| `activities` | activity list | type, distance_km, duration_min, avg_pace_min_per_km, avg_hr, elevation, training_load, aerobic_te, vo2max |
| `daily` | daily summaries | steps, resting_hr, avg_stress, body_battery_high/low, intensity minutes, calories |
| `sleep` | sleep stats + scores | sleep_hours, deep/light/rem/awake hours, sleep_score |
| `hrv` | HRV status | last_night_avg, weekly_avg, baseline, status |
| `weight` | body composition | weight_kg, body_fat_pct, muscle_mass_kg |
| `vo2max` | max metrics | vo2max (running, cycling), fitness_age |
| `training_readiness` | readiness | score, level |
| `personal_records` | PRs | label, value, date, activity_id |

### Named metrics (for trend / chart tools)

`steps`, `resting_hr`, `stress`, `body_battery_high`, `intensity_minutes`, `sleep_hours`,
`deep_sleep_hours`, `sleep_score`, `hrv`, `training_readiness`, `weight_kg`, `body_fat_pct`,
`vo2max`, and activity metrics you can filter by type (`running`, `cycling`, ...):
`distance_km`, `duration_hours`, `activity_count`, `elevation_gain_m`, `training_load`,
`pace_min_per_km` (time-weighted), `speed_kmh`. `data_overview` lists them all.

Trend verdicts know which way is good (a falling resting HR or pace is "improving"), and
they only call something a trend if the slope stands out from day-to-day noise.

## Setup

Requires macOS or Linux, [Claude Desktop](https://claude.ai/download) (for the interactive
dashboard) and [uv](https://docs.astral.sh/uv/), which pulls in Python 3.13 by itself:

```bash
brew install uv
```

**1. Log in to Garmin once.** You type your password and MFA code in your own terminal;
only login tokens are saved, in `~/.garminconnect`:

```bash
uvx --from git+https://github.com/drax0945/garmin-mcp garmin-mcp login
```

**2. Connect it to Claude Desktop.** Open
`~/Library/Application Support/Claude/claude_desktop_config.json` (create it if it doesn't
exist) and add the `garmin` entry under `mcpServers`, keeping anything else in the file:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/opt/homebrew/bin/uvx",
      "args": ["--from", "git+https://github.com/drax0945/garmin-mcp", "garmin-mcp"]
    }
  }
}
```

`command` must be the full path that `which uvx` prints (Claude Desktop doesn't see your
shell's PATH). Then quit Claude Desktop completely (Cmd+Q) and reopen it.

For Claude Code instead (charts come back as images there):

```bash
claude mcp add garmin -s user -- uvx --from git+https://github.com/drax0945/garmin-mcp garmin-mcp
```

**3. That's it for data.** While Claude is open, the server keeps your data current by
itself: recent days within a minute, then every year back to your first activity in the
background. Several years can take an hour or so the first time. To load everything now
instead, or to see how far it has got:

```bash
uvx --from git+https://github.com/drax0945/garmin-mcp garmin-mcp sync --all
```

```bash
uvx --from git+https://github.com/drax0945/garmin-mcp garmin-mcp status
```

If Garmin rate-limits a long run, it stops and resumes later on its own.

To update to the newest version later, add `--refresh` after `uvx` once, or run
`uv cache clean garmin-mcp`.

Then ask things like:

- "How has my resting HR trended since I started marathon training?"
- "Chart my weekly running distance, sleep and HRV for the last 6 months."
- "Compare November vs October running volume and pace."
- "Show my training calendar for the year."
- "What are my PRs, and when was my biggest week?"
- "Which month did I sleep best, and did my HRV follow?"

### Interactive dashboard in Claude

Ask "show my Garmin dashboard" (optionally "for running, last year, by month"). In Claude
Desktop's chat this opens an interactive dashboard in the conversation, built as an
[MCP App](https://modelcontextprotocol.io/extensions/apps/overview):

- **Overview**: headline numbers vs the previous period, a year-long training calendar,
  distance, resting HR, sleep and HRV
- **Training**: distance and time per day/week/month, pace (or speed for rides), activity
  mix, and a sortable list of workouts
- **Health**: resting HR, HRV, sleep, sleep score, steps, Body Battery, stress, intensity
  minutes, weight, VO2 max, training readiness
- **Records**: Garmin PRs plus all-time bests
- Date range (30D to All), day/week/month grouping, an activity filter, hover values, and a
  table view on every chart; follows Claude's light/dark theme
- **Ask Claude**: type a question, pick a suggested one, or click a bar, point or calendar
  day and choose "Ask Claude about this week". The question goes into the chat with the
  current view attached, and Claude answers there using the Garmin tools. The dashboard
  also tells Claude what you're looking at, so "why did this drop?" typed in the normal
  chat box works too
- Shows when data last synced and how much history has loaded; a **Refresh** button lights
  up when new data has arrived

The page pulls your data through `dashboard_data`, a tool only the page can call, so the
history doesn't go into Claude's context. Claude Code and other clients without MCP Apps
get a text summary and a static overview image instead. After changing the server, quit
and reopen Claude Desktop so it reloads it.

### Try it without a Garmin account

```bash
GARMIN_MCP_DB=/tmp/garmin-demo.db uvx --from git+https://github.com/drax0945/garmin-mcp garmin-mcp demo
```

This writes 400 days of synthetic, Garmin-shaped data. Charts drawn from it are captioned
as synthetic. Point the server at it with the same `GARMIN_MCP_DB` (see Configuration).

## Configuration

Settings come from environment variables. In Claude Desktop, put them in an `"env"` block
next to `"args"`, e.g. `"env": {"GARMIN_MCP_SYNC_MINUTES": "30"}`. From a clone, a `.env`
in the project root also works (see `.env.example`).

| Variable | Default | |
|---|---|---|
| `GARMIN_TOKENSTORE` | `~/.garminconnect` | saved login tokens |
| `GARMIN_MCP_DB` | `~/.garmin-mcp/garmin.db` | local cache |
| `GARMIN_MCP_CHARTS` | `~/.garmin-mcp/charts` | saved chart PNGs |
| `GARMIN_MCP_SYNC_MINUTES` | `15` | background sync interval while the server runs; `0` turns it off |
| `GARMIN_EMAIL` / `GARMIN_PASSWORD` | unset | only read by `login`; prompting is safer |

## Privacy

Everything stays on your machine: tokens in `~/.garminconnect`, data in `~/.garmin-mcp`.
`.env`, databases and tokens are gitignored. `run_sql` opens the database read-only and
refuses writes, `ATTACH` and `PRAGMA`.

## Development

Work from a clone:

```bash
git clone https://github.com/drax0945/garmin-mcp && cd garmin-mcp
uv sync
uv run garmin-mcp login
```

Point Claude at the clone with `"command": "<path to uv>"` and
`"args": ["--directory", "<path to the clone>", "run", "garmin-mcp"]`. Run the tests with:

```bash
uv run pytest
```

Layout: `src/garmin_mcp/` holds `client.py` (auth), `sync.py` (fetch + JSON→row extractors,
history backfill), `autosync.py` (background sync, lock, status),
`db.py` (schema, read-only SQL), `analytics.py` (metrics, trends, records), `charts.py`
(matplotlib), `dashboard.py` + `dashboard_app.html` (the MCP App), `server.py` (MCP tools),
and `demo.py` (synthetic data).

## Next steps

- [ ] First real sync: check the extractors against your actual Garmin JSON (some field
      names were inferred and are read defensively; anything missed is still in `raw`)
- [ ] Per-activity detail: laps, splits, HR zones, and FIT downloads for second-by-second data
- [ ] Training-load analytics: acute:chronic ratio, ramp rate, polarisation by HR zone
- [ ] Optional launchd job to sync even while Claude is closed (today it syncs whenever
      the server runs, and catches up within a minute of opening Claude)
