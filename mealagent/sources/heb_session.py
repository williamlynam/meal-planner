"""HEB sign-in through your own Edge (or Chrome), started the normal way.

heb.com's bot protection blocks browsers that a script launches and drives:
the HEB server's bundled Chromium gets "errorCode 15", and Playwright-launched
Edge gets "too many requests". So we start your installed browser as a plain
program with its own profile (~/.mealagent/heb-browser), let the page load like
any visit, and only then attach over the DevTools port to copy cookies and
localStorage into the file the HEB server reads (~/.texas-grocery-mcp/auth.json).

HEB's bot-check token (reese84) only lasts minutes, so `fresh()` reopens that
profile off-screen to renew it before each run that talks to HEB.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PROFILE = Path(os.environ.get("HEB_BROWSER_PROFILE") or Path.home() / ".mealagent" / "heb-browser")
AUTH_PATH = Path(os.environ.get("AUTH_STATE_PATH") or Path.home() / ".texas-grocery-mcp" / "auth.json")
HOME = "https://www.heb.com"
LOGIN = "https://www.heb.com/my-account/login"
SESSION_COOKIES = {"sat", "DYN_USER_ID"}          # what the HEB server checks for
DOMAIN = "heb.com"


def _browser_exe() -> str:
    if os.environ.get("HEB_BROWSER"):
        return os.environ["HEB_BROWSER"]
    pf, pf86, local = (os.environ.get(k, "") for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"))
    candidates = [
        Path(pf86) / "Microsoft/Edge/Application/msedge.exe",
        Path(pf) / "Microsoft/Edge/Application/msedge.exe",
        Path(pf) / "Google/Chrome/Application/chrome.exe",
        Path(pf86) / "Google/Chrome/Application/chrome.exe",
        Path(local) / "Google/Chrome/Application/chrome.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
        if shutil.which(name):
            return shutil.which(name)
    raise RuntimeError("Couldn't find Edge or Chrome. Set HEB_BROWSER in .env to its .exe path.")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# No console window flashing up when the desktop app (pythonw) runs a helper.
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _close_leftovers(offscreen_only: bool, profile: Path = PROFILE) -> None:
    """End browsers still running on this profile. A launch on a profile that's
    already open just hands its page to the running browser, which never opens our
    debugging port, so every renewal would fail. One is left behind when the
    program using it is stopped mid-renewal, before it could close the browser."""
    marker = "-32000" if offscreen_only else ""          # off-screen windows are ours
    if os.name == "nt":
        script = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*"
                  f"{profile}*' -and $_.CommandLine -like '*{marker}*' -and "
                  "$_.CommandLine -notlike '*--type=*' } | ForEach-Object { $_.ProcessId }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=60, **_NO_WINDOW).stdout
        for pid in out.split():
            subprocess.run(["taskkill", "/T", "/F", "/PID", pid], capture_output=True, **_NO_WINDOW)
    else:
        for pid, _ in _running_on(profile, marker):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    time.sleep(1)                                        # let it release the profile
    if os.name != "nt" and not _running_on(profile):
        # Chrome marks a profile in use with a link naming the computer. A killed browser
        # leaves it behind, and a rebuilt container has a new name, so Chrome would refuse
        # the profile as "in use by another computer".
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            (profile / name).unlink(missing_ok=True)


def _running_on(profile: Path, marker: str = "") -> list[tuple[int, str]]:
    """Linux/macOS: (pid, command line) of the browsers running on this profile."""
    out = subprocess.run(["ps", "-wweo", "pid=,args="], capture_output=True, text=True).stdout
    rows = [line.strip().partition(" ") for line in out.splitlines()]
    return [(int(pid), args) for pid, _, args in rows
            if f"--user-data-dir={profile} " in args + " " and marker in args and "--type=" not in args]


@contextmanager
def _browser(url: str, offscreen: bool, profile: Path = PROFILE):
    """Start the browser as a normal program on `url`, yield a CDP endpoint, then close it."""
    # Off-screen renewals only clear off-screen leftovers, so they never close a
    # sign-in window you're using; signing in starts clean.
    _close_leftovers(offscreen_only=offscreen, profile=profile)
    port = _free_port()
    args = [_browser_exe(), f"--user-data-dir={profile}", f"--remote-debugging-port={port}",
            "--no-first-run", "--no-default-browser-check",
            *shlex.split(os.environ.get("HEB_BROWSER_ARGS", "")), url]
    if offscreen:
        args[1:1] = ["--window-position=-32000,-32000", "--window-size=800,600"]
    elif os.environ.get("MEALAGENT_VNC_PORT"):
        args[1:1] = ["--start-maximized"]                # fill the server's virtual screen
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(args)
    endpoint = f"http://127.0.0.1:{port}"
    try:
        yield endpoint
    finally:
        # Edge's launcher hands the window to another process, so ending `proc`
        # alone leaves a hidden browser running; that one then answers every later
        # launch on this profile with its old bot token. Ask the browser to quit.
        _quit(endpoint)
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def _quit(endpoint: str) -> None:
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(endpoint, timeout=5000)
            browser.new_browser_cdp_session().send("Browser.close")
    except Exception:
        pass                                             # already gone


def _grab(endpoint: str, wait_for_token_s: float = 0) -> dict:
    """Attach to the running browser and copy HEB's cookies and localStorage."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        for _ in range(30):                              # browser may still be starting
            try:
                browser = p.chromium.connect_over_cdp(endpoint)
                break
            except Exception:
                time.sleep(1)
        else:
            raise RuntimeError("Couldn't connect to the browser window.")
        ctx = browser.contexts[0]
        for _ in range(15):
            page = next((pg for pg in ctx.pages if DOMAIN in pg.url), None)
            if page:
                break
            time.sleep(1)
        else:
            raise RuntimeError("No H-E-B tab is open in that browser window.")
        # The profile still holds the token from its last visit, so wait for HEB's
        # page to replace it with one that hasn't expired, not just for any token.
        deadline = time.time() + wait_for_token_s
        while True:
            store = page.evaluate("Object.entries(window.localStorage)")
            ls = [{"name": k, "value": v} for k, v in store]
            if _reese84_ok({"origins": [{"localStorage": ls}]}) or time.time() >= deadline:
                break
            time.sleep(1)
        state = {"cookies": [c for c in ctx.cookies() if DOMAIN in c.get("domain", "")],
                 "origins": [{"origin": HOME,
                              "localStorage": [{"name": k, "value": v} for k, v in store]}]}
        browser.close()                                  # detaches; _browser quits the browser
    return state


def _save(state: dict) -> dict:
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
    return any(c.get("name") in SESSION_COOKIES and DOMAIN in c.get("domain", "")
               and (c.get("expires", -1) in (-1, None) or c["expires"] > now)
               for c in state.get("cookies", []))


def load() -> dict:
    try:
        return json.loads(AUTH_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def login(wait_for_user) -> dict:
    """Open the browser on HEB's sign-in page; `wait_for_user()` returns once the
    person says they're signed in, or False to close the window without saving.
    Returns the saved state."""
    with _browser(LOGIN, offscreen=False) as endpoint:
        if wait_for_user() is False:
            return load()
        return _save(_grab(endpoint, wait_for_token_s=10))


QUERIES_PATH = Path(os.environ.get("HEB_QUERIES_PATH") or Path.home() / ".mealagent" / "heb-queries.json")


def saved_queries() -> dict[str, str]:
    """HEB query ids recorded from heb.com's own pages: {operation name: sha256}.
    heb_server.py gives these to the HEB server in place of its built-in ones."""
    try:
        return json.loads(QUERIES_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def remember_queries(found: dict[str, str]) -> None:
    if found:
        QUERIES_PATH.parent.mkdir(parents=True, exist_ok=True)
        QUERIES_PATH.write_text(json.dumps({**saved_queries(), **found}, indent=1, sort_keys=True))


def _query_ids(post_data: str | None, url: str) -> dict[str, str]:
    """{operation: id} from one GraphQL request, sent as JSON (one or a batch) or in the URL."""
    from urllib.parse import parse_qs, urlparse

    try:
        body = json.loads(post_data or "null")
    except json.JSONDecodeError:
        body = None
    if body is None:
        q = parse_qs(urlparse(url).query)
        body = {"operationName": (q.get("operationName") or [None])[0],
                "extensions": json.loads((q.get("extensions") or ["{}"])[0])}
    out = {}
    for op in body if isinstance(body, list) else [body]:
        if not isinstance(op, dict):
            continue
        sha = ((op.get("extensions") or {}).get("persistedQuery") or {}).get("sha256Hash")
        if op.get("operationName") and sha:
            out[op["operationName"]] = sha
    return out


def capture_queries(url: str, answer, timeout_s: float = 900) -> dict[str, str]:
    """Open the HEB window on `url` and record the query ids heb.com's own page
    sends while you use it. HEB rotates these ids when it updates its site, and
    the HEB server's built-in ones then stop working. `answer()` returns None to
    keep waiting, True to save what was seen, False to close without saving."""
    from playwright.sync_api import sync_playwright

    found: dict[str, str] = {}
    with _browser(url, offscreen=False) as endpoint, sync_playwright() as p:
        for _ in range(30):                              # browser may still be starting
            try:
                browser = p.chromium.connect_over_cdp(endpoint)
                break
            except Exception:
                time.sleep(1)
        else:
            raise RuntimeError("Couldn't connect to the browser window.")
        ctx = browser.contexts[0]
        ctx.on("request", lambda req: found.update(_query_ids(req.post_data, req.url))
               if "graphql" in req.url else None)
        deadline, done = time.time() + timeout_s, None
        while done is None and time.time() < deadline:
            ctx.pages[0].wait_for_timeout(500)           # lets Playwright deliver request events
            done = answer()
        browser.close()
    if done:
        remember_queries(found)
        return found
    return {}


def forget(profile: Path) -> None:
    """Sign a planner browser profile out by deleting its cookies."""
    if not profile.exists():
        return
    _close_leftovers(offscreen_only=False, profile=profile)     # it holds its cookie file open
    for f in (*profile.glob("*/Network/Cookies*"), *profile.glob("*/Cookies*")):
        f.unlink(missing_ok=True)


def logout() -> None:
    """Forget the HEB sign-in here. (The browser profile too: fresh() reads it back.)"""
    forget(PROFILE)
    AUTH_PATH.unlink(missing_ok=True)


def status() -> dict:
    """{"signed_in": ...} for the UI: whether HEB's session cookie is saved and unexpired."""
    return {"signed_in": signed_in(load())}


def fresh() -> dict:
    """Renew HEB's short-lived bot token from the saved profile, off-screen.
    Does nothing if the token is still good or you haven't signed in yet."""
    state = load()
    if not PROFILE.exists() or _reese84_ok(state):
        return state
    with _browser(HOME, offscreen=True) as endpoint:
        time.sleep(5)                                    # let the page and bot check load untouched
        return _save(_grab(endpoint, wait_for_token_s=20))


WEB_PROFILE = Path.home() / ".mealagent" / "web-browser"   # recipe sites; kept apart from HEB's


def page_html(url: str, wait_s: float = 25) -> str:
    """A page's HTML as your browser sees it, loaded off-screen like a normal visit,
    for sites that refuse plain requests (their bot protection answers 403)."""
    from playwright.sync_api import sync_playwright

    with _browser(url, offscreen=True, profile=WEB_PROFILE) as endpoint, sync_playwright() as p:
        for _ in range(30):
            try:
                browser = p.chromium.connect_over_cdp(endpoint)
                break
            except Exception:
                time.sleep(1)
        else:
            raise RuntimeError("Couldn't connect to the browser window.")
        host = url.split("/")[2]
        deadline, html = time.time() + wait_s, ""
        while time.time() < deadline:                   # wait for the page and any bot check
            page = next((pg for pg in browser.contexts[0].pages if host in pg.url), None)
            if page:
                try:
                    html = page.content()
                except Exception:                       # navigating (a bot check redirecting)
                    html = ""
                if "application/ld+json" in html:
                    break
            time.sleep(1)
        browser.close()
    return html
