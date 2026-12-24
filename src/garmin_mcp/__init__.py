"""garmin-mcp: an MCP server for querying, trending and charting your Garmin Connect history."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date


def main() -> None:
    parser = argparse.ArgumentParser(prog="garmin-mcp", description=__doc__)
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="Run the MCP server over stdio (default)")
    sub.add_parser("login", help="Log in to Garmin Connect once and save tokens")
    p_sync = sub.add_parser("sync", help="Pull Garmin data into the local cache")
    p_sync.add_argument("--since", type=date.fromisoformat, help="Re-fetch from YYYY-MM-DD (default: incremental)")
    p_sync.add_argument("--all", action="store_true", help="Also load every year of history, back to your first activity")
    p_sync.add_argument("--datasets", help="Comma-separated subset, e.g. activities,daily,sleep")
    sub.add_parser("status", help="Show what is in the local cache")
    p_demo = sub.add_parser("demo", help="Fill a database with synthetic data to try the server without Garmin")
    p_demo.add_argument("--days", type=int, default=400)
    args = parser.parse_args()

    if args.cmd in (None, "serve"):
        from .server import run

        run()
    elif args.cmd == "login":
        from .client import interactive_login

        interactive_login()
    elif args.cmd == "sync":
        from . import db
        from .client import get_client
        from .config import get_settings
        from .sync import sync

        from .autosync import ensure_history_start, sync_lock
        from .sync import backfill

        path = get_settings().db_path
        datasets = args.datasets.split(",") if args.datasets else None
        with sync_lock(path) as got:
            if not got:
                print("Claude's background sync is running; waiting for it to pause ...")
        with sync_lock(path, wait=True):
            conn = db.connect(path)
            client = get_client()
            print(f"Syncing into {path} ...")
            report = sync(client, conn, since=args.since, datasets=datasets)
            failed = any("error" in v for v in report.values())
            if args.all and not failed:
                floor = ensure_history_start(client, conn, force=True)
                print(f"Loading history back to {floor} (your first activity) ...")
                hist = backfill(client, conn, floor=floor, datasets=[d for d in datasets or [] if d != "personal_records"] or None)
                report["history"] = hist
                failed = not hist["done"]
            print(json.dumps(report, indent=2))
        if failed:
            sys.exit(1)
    elif args.cmd == "status":
        from . import db
        from .config import get_settings

        from .autosync import status

        conn = db.connect(get_settings().db_path)
        info = db.describe(conn)
        for t in db.DATA_TABLES:
            i = info[t]
            print(f"{t:20s} {i['rows']:>7} rows  {i.get('date_range', '')}")
        st = status(conn)
        print()
        print(f"auto-sync       {'on, every ' + str(st['interval_min']) + ' min while Claude is open' if st['enabled'] else 'off'}")
        print(f"last sync       {st['last_run'] or 'never'}  ({st['last_status'] or '-'})")
        print(f"synced through  {st['synced_through'] or '-'}")
        if st["history_start"]:
            done = "complete" if st["history_complete"] else f"{st['history_pct']}% loaded, back to {st['history_loaded_from']}"
            print(f"history         from {st['history_start']}: {done}")
    elif args.cmd == "demo":
        from .config import get_settings
        from .demo import seed

        path = get_settings().db_path
        seed(path, days=args.days)
        print(f"Wrote synthetic demo data to {path}")
