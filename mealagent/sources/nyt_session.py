"""NYT Cooking sign-in through a browser window, instead of copying a cookie by hand.

Works like HEB's (heb_session.py): your installed browser opens NYT's own sign-in page
with a profile kept for this, you sign in there, and the planner then reads the two
things nyt-cooking-mcp needs from that profile: the NYT-S cookie and your user number.
They're tried on your recipe box first, so a sign-in that didn't finish never replaces
one that works. The planner never sees your password.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from urllib.parse import unquote

from . import heb_session, nyt
from .mcp_client import AuthRequired, ToolError

PROFILE = Path.home() / ".mealagent" / "nyt-browser"
SITE = "https://cooking.nytimes.com"
LOGIN = ("https://myaccount.nytimes.com/auth/login?redirect_uri="
         "https%3A%2F%2Fcooking.nytimes.com%2Frecipe-box")


class NotSignedIn(RuntimeError):
    """The window didn't end up with a sign-in that works, in words for the page."""


def credentials(cookies: list[dict]) -> tuple[str, str] | None:
    """(NYT-S cookie, user number) from the browser's cookies, or None when signed out.
    The number is regi_id= in regi_cookie, or uid= in nyt-jkidd (0 when signed out)."""
    found = {c["name"]: c["value"] for c in cookies}
    for name, key in (("regi_cookie", "regi_id"), ("nyt-jkidd", "uid")):
        m = re.search(rf"\b{key}=([1-9]\d*)", unquote(found.get(name, "")))
        if m and found.get("NYT-S"):
            return found["NYT-S"], m.group(1)
    return None


def _cookies(endpoint: str) -> list[dict]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        for _ in range(10):
            try:
                browser = p.chromium.connect_over_cdp(endpoint)
                break
            except Exception:
                time.sleep(1)
        else:
            raise NotSignedIn("The NYT window was closed before the planner could read the sign-in.")
        ctx = browser.contexts[0]
        out = ctx.cookies(SITE)
        if not credentials(out) and ctx.pages:
            # Signing in can end on another NYT page, and some cookies come with NYT
            # Cooking's own, so open that before deciding you aren't signed in.
            try:
                ctx.pages[0].goto(SITE + "/recipe-box", timeout=15000, wait_until="domcontentloaded")
                ctx.pages[0].wait_for_timeout(2000)
            except Exception:
                pass                                     # what cookies there are still count
            out = ctx.cookies(SITE)
        browser.close()                                  # detaches; _browser quits the browser
    return out


def save(cookie: str, user_id: str) -> int:
    """Keep a sign-in, once it has opened your recipe box. Returns how many recipes are there."""
    with nyt.server({"NYT_S_COOKIE": cookie, "NYT_USER_ID": user_id}) as s:
        try:
            box = s.call(nyt.T_SAVED, page=1)
        except AuthRequired as e:
            raise NotSignedIn("NYT didn't accept that sign-in.") from e
        except ToolError as e:
            raise NotSignedIn(f"Couldn't check the sign-in with NYT, so it wasn't saved. ({e})") from e
        nyt.login(s, cookie, user_id)
    if os.environ.get("NYT_S_COOKIE"):
        raise NotSignedIn("Signed in, but .env still has an NYT_S_COOKIE, which is used instead. "
                          "Remove it and NYT_USER_ID, then restart the planner.")
    return int(box.get("total") or 0) if isinstance(box, dict) else 0


def login(wait_for_user) -> int | None:
    """Open NYT's sign-in page; `wait_for_user()` returns once the person says they're
    signed in, or False to close without saving (then this returns None)."""
    with heb_session._browser(LOGIN, offscreen=False, profile=PROFILE) as endpoint:
        if wait_for_user() is False:
            return None
        found = credentials(_cookies(endpoint))
    if not found:
        raise NotSignedIn("That window isn't signed in to NYT yet.")
    return save(*found)


def logout() -> None:
    """Forget the NYT sign-in here."""
    if os.environ.get("NYT_S_COOKIE"):
        raise NotSignedIn("This NYT sign-in comes from NYT_S_COOKIE in .env. Remove it there, "
                          "then restart the planner.")
    from nyt_cooking_mcp.config import clear_credentials
    heb_session.forget(PROFILE)
    clear_credentials()


def signed_in() -> bool:
    """Whether a sign-in is saved (it may have expired; syncing finds out)."""
    try:
        from nyt_cooking_mcp.config import get_cookie, get_user_id
    except ImportError:
        return False
    return bool(get_cookie() and get_user_id())
