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
- **Incremental sync.** Each dataset remembers what it has fetched. A normal sync re-reads
  the last 3 days (Garmin fills sleep/HRV in late) up to today. Backfills go in 28-day
  chunks with a pause between requests, saving progress after each chunk, so a
  rate-limited run just resumes next time.
- **Three tool families**, plus raw SQL for anything they don't cover:
  - *Query*: `list_activities`, `get_activity`, `query_metric`, `run_sql` (read-only)
  - *Trends & records*: `analyze_trend`, `compare_periods`, `personal_records`
  - *Visualize* (PNG returned inline, also saved to `~/.garmin-mcp/charts`):
    `plot_metrics`, `plot_activity_calendar`, `plot_activity_breakdown`,
    `compare_periods(chart=true)`
  - *Housekeeping*: `sync_garmin`, `data_overview`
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

Requires [uv](https://docs.astral.sh/uv/) (Python 3.13 is pulled in automatically).

```bash
uv sync
```

**1. Log in once** (you type your password and MFA code in your own terminal; nothing is stored except tokens):

```bash
uv run garmin-mcp login
```

**2. Backfill your history.** Start with a year, then go further back if you want:

```bash
uv run garmin-mcp sync --since 2025-01-01
```

```bash
uv run garmin-mcp status
```

If Garmin rate-limits a long backfill, wait a while and run the same command again; it resumes.

**3. Connect it to Claude.**

Claude Code:

```bash
claude mcp add garmin -s user -- uv --directory /Users/anshmahapatra/Documents/garmin run garmin-mcp
```

Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["--directory", "/Users/anshmahapatra/Documents/garmin", "run", "garmin-mcp"]
    }
  }
}
```

Then ask things like:

- "How has my resting HR trended since I started marathon training?"
- "Chart my weekly running distance, sleep and HRV for the last 6 months."
- "Compare November vs October running volume and pace."
- "Show my training calendar for the year."
- "What are my PRs, and when was my biggest week?"
- "Which month did I sleep best, and did my HRV follow?"

### Try it without a Garmin account

```bash
GARMIN_MCP_DB=/tmp/garmin-demo.db uv run garmin-mcp demo
```

This writes 400 days of synthetic, Garmin-shaped data. Charts drawn from it are captioned
as synthetic. Point the server at it with the same `GARMIN_MCP_DB`.

## Configuration

Settings come from the environment or a `.env` in the project root (see `.env.example`):

| Variable | Default | |
|---|---|---|
| `GARMIN_TOKENSTORE` | `~/.garminconnect` | saved login tokens |
| `GARMIN_MCP_DB` | `~/.garmin-mcp/garmin.db` | local cache |
| `GARMIN_MCP_CHARTS` | `~/.garmin-mcp/charts` | saved chart PNGs |
| `GARMIN_EMAIL` / `GARMIN_PASSWORD` | unset | only read by `login`; prompting is safer |

## Privacy

Everything stays on your machine: tokens in `~/.garminconnect`, data in `~/.garmin-mcp`.
`.env`, databases and tokens are gitignored. `run_sql` opens the database read-only and
refuses writes, `ATTACH` and `PRAGMA`.

## Development

```bash
uv run pytest
```

Layout: `src/garmin_mcp/` holds `client.py` (auth), `sync.py` (fetch + JSON→row extractors),
`db.py` (schema, read-only SQL), `analytics.py` (metrics, trends, records), `charts.py`
(matplotlib), `server.py` (MCP tools), and `demo.py` (synthetic data).

## Next steps

- [ ] First real sync: check the extractors against your actual Garmin JSON (some field
      names were inferred and are read defensively; anything missed is still in `raw`)
- [ ] Interactive dashboard as an MCP App (the SDK ships `mcp.server.apps`), so charts
      can be filtered and hovered inside Claude
- [ ] Per-activity detail: laps, splits, HR zones, and FIT downloads for second-by-second data
- [ ] Training-load analytics: acute:chronic ratio, ramp rate, polarisation by HR zone
- [ ] Scheduled background sync (launchd) so the cache is always current
