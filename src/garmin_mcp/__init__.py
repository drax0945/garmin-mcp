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
    p_sync.add_argument("--since", type=date.fromisoformat, help="Backfill from YYYY-MM-DD (default: incremental)")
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

        conn = db.connect(get_settings().db_path)
        datasets = args.datasets.split(",") if args.datasets else None
        print(f"Syncing into {get_settings().db_path} ...")
        report = sync(get_client(), conn, since=args.since, datasets=datasets)
        print(json.dumps(report, indent=2))
        if any("error" in v for v in report.values()):
            sys.exit(1)
    elif args.cmd == "status":
        from . import db
        from .config import get_settings

        conn = db.connect(get_settings().db_path)
        info = db.describe(conn)
        for t in db.DATA_TABLES:
            i = info[t]
            print(f"{t:20s} {i['rows']:>7} rows  {i.get('date_range', '')}")
    elif args.cmd == "demo":
        from .config import get_settings
        from .demo import seed

        path = get_settings().db_path
        seed(path, days=args.days)
        print(f"Wrote synthetic demo data to {path}")
