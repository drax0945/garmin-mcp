"""Paths and settings, read from the environment (and a project .env if present)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# The MCP client usually launches the server from some other working directory,
# so look for .env both in the cwd and at the project root next to src/.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(Path.cwd() / ".env", override=False)
load_dotenv(_PROJECT_ROOT / ".env", override=False)


def _path(var: str, default: str) -> Path:
    return Path(os.getenv(var) or default).expanduser()


@dataclass(frozen=True)
class Settings:
    tokenstore: Path
    db_path: Path
    charts_dir: Path
    email: str | None
    password: str | None


def get_settings() -> Settings:
    return Settings(
        tokenstore=_path("GARMIN_TOKENSTORE", "~/.garminconnect"),
        db_path=_path("GARMIN_MCP_DB", "~/.garmin-mcp/garmin.db"),
        charts_dir=_path("GARMIN_MCP_CHARTS", "~/.garmin-mcp/charts"),
        email=os.getenv("GARMIN_EMAIL") or None,
        password=os.getenv("GARMIN_PASSWORD") or None,
    )
