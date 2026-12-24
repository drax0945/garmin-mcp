"""Garmin Connect login: one interactive login stores tokens; everything else reuses them.

Garmin has no public personal-data API, so this uses the community `garminconnect`
library (which talks to the same endpoints as the Connect web app). The password is
only ever needed once, by `garmin-mcp login`, run by you in a terminal. The MCP
server itself only ever loads the saved tokens.
"""

from __future__ import annotations

import getpass

from garminconnect import Garmin, GarminConnectAuthenticationError

from .config import get_settings


class NotLoggedInError(RuntimeError):
    pass


def get_client() -> Garmin:
    """Return a logged-in client using saved tokens. Never prompts."""
    s = get_settings()
    token_file = s.tokenstore / "garmin_tokens.json"
    if not token_file.exists():
        raise NotLoggedInError(
            f"No Garmin tokens at {token_file}. Run `uv run garmin-mcp login` in a terminal first."
        )
    garmin = Garmin()
    try:
        garmin.login(str(s.tokenstore))
    except GarminConnectAuthenticationError as e:
        raise NotLoggedInError(
            f"Saved Garmin tokens were rejected ({e}). Run `uv run garmin-mcp login` again."
        ) from e
    return garmin


def interactive_login() -> None:
    """Prompt for credentials (and MFA code if asked), then save tokens to the tokenstore."""
    s = get_settings()
    email = s.email or input("Garmin email: ").strip()
    password = s.password or getpass.getpass("Garmin password: ")
    s.tokenstore.mkdir(parents=True, exist_ok=True, mode=0o700)

    garmin = Garmin(
        email=email,
        password=password,
        prompt_mfa=lambda: input("MFA code: ").strip(),
    )
    garmin.login(str(s.tokenstore))
    print(f"Logged in as {garmin.get_full_name()}. Tokens saved to {s.tokenstore}.")
    print(
        "Claude now syncs your data on its own while it's open: recent days first, then every year back to "
        "your first activity. To load everything now instead, run `uv run garmin-mcp sync --all`."
    )
