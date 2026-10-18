"""HEB sign-in through your own Chrome (or Edge) instead of the HEB server's
bundled Chromium, which heb.com's bot protection blocks ("errorCode 15").

We keep a dedicated browser profile in ~/.mealagent/heb-browser so you sign in
once, and write its cookies and localStorage to the file the HEB server reads
(~/.texas-grocery-mcp/auth.json). HEB's bot-check token (reese84) only lasts
minutes, so `fresh()` reopens that profile briefly to renew it before each run
that talks to HEB.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

PROFILE = Path(os.environ.get("HEB_BROWSER_PROFILE") or Path.home() / ".mealagent" / "heb-browser")
AUTH_PATH = Path(os.environ.get("AUTH_STATE_PATH") or Path.home() / ".texas-grocery-mcp" / "auth.json")
HOME = "https://www.heb.com"
LOGIN = "https://www.heb.com/my-account/login"
SESSION_COOKIES = {"sat", "DYN_USER_ID"}          # what the HEB server checks for


def _open(p, offscreen: bool):
    args = ["--disable-blink-features=AutomationControlled", "--no-first-run",
            "--no-default-browser-check"]
    if offscreen:
        args.append("--window-position=-32000,-32000")
    last = None
    for channel in ("chrome", "msedge"):                 # installed browsers, not bundled Chromium
        try:
            return p.chromium.launch_persistent_context(
                str(PROFILE), channel=channel, headless=False, args=args,
                ignore_default_args=["--enable-automation"], no_viewport=True)
        except Exception as e:                           # that browser isn't installed
            last = e
    raise RuntimeError(f"Couldn't start Chrome or Edge: {last}")


def _save(ctx) -> dict:
    state = ctx.storage_state()
    # The HEB server reads reese84 from the first origin, so put heb.com first.
    state["origins"].sort(key=lambda o: "www.heb.com" not in o.get("origin", ""))
    AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    AUTH_PATH.write_text(json.dumps(state))
    return state


def _reese84_ok(state: dict, margin_s: int = 60) -> bool:
    for origin in state.get("origins", []):
        for item in origin.get("localStorage", []):
            if item.get("name") == "reese84":
                try:
                    renew = json.loads(item.get("value", "{}")).get("renewTime")
                except json.JSONDecodeError:
                    return False
                return bool(renew) and renew / 1000 - margin_s > time.time()
    return False


def signed_in(state: dict) -> bool:
    now = datetime.now(timezone.utc).timestamp()
    return any(c.get("name") in SESSION_COOKIES and "heb.com" in c.get("domain", "")
               and (c.get("expires", -1) in (-1, None) or c["expires"] > now)
               for c in state.get("cookies", []))


def load() -> dict:
    try:
        return json.loads(AUTH_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def login(wait_for_user) -> dict:
    """Open a visible browser on HEB's sign-in page; `wait_for_user()` returns
    once the person says they're signed in. Returns the saved state."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = _open(p, offscreen=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(LOGIN, wait_until="domcontentloaded")
        wait_for_user()
        page.goto(HOME, wait_until="load")
        page.wait_for_timeout(3000)                      # let the bot check write reese84
        state = _save(ctx)
        ctx.close()
    return state


def fresh() -> dict:
    """Renew HEB's short-lived bot token from the saved profile, out of sight.
    Does nothing if the token is still good or you haven't signed in yet."""
    state = load()
    if not PROFILE.exists() or _reese84_ok(state):
        return state
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = _open(p, offscreen=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(HOME, wait_until="load")
        page.wait_for_timeout(3000)
        state = _save(ctx)
        ctx.close()
    return state
