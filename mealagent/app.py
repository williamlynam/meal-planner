"""The meal planner as a desktop app: one window, no terminal.

    pythonw -m mealagent.app

starts the local server (unless it's already running) and opens the planner in its
own Edge or Chrome app window, with no tabs or address bar and its own taskbar
button. Closing that window stops the server. `mealagent shortcut` puts this on your
Desktop and Start menu. With pythonw there's no console, so output goes to
~/.mealagent/app.log.
"""
from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

PORT = int(os.environ.get("MEALAGENT_PORT") or 8765)
HOME = Path.home() / ".mealagent"
WINDOW_PROFILE = HOME / "app-window"           # its own profile, so the window is its own process
LOG = HOME / "app.log"


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def open_window(url: str) -> int | None:
    """Open the app window; returns its debugging port, to tell when it's closed.
    None when the window was already open (the browser just brings it forward)."""
    from .sources.heb_session import _browser_exe

    already_open = (WINDOW_PROFILE / "lockfile").exists() or (WINDOW_PROFILE / "SingletonLock").exists()
    port = _free_port()
    WINDOW_PROFILE.mkdir(parents=True, exist_ok=True)
    # ?app=1 tells the page it's in the app window, so it sends links to your
    # default browser instead of opening them in this Edge window.
    subprocess.Popen([_browser_exe(), f"--app={url}/?app=1", f"--user-data-dir={WINDOW_PROFILE}",
                      f"--remote-debugging-port={port}", "--no-first-run",
                      "--no-default-browser-check", "--window-size=1280,900"])
    return None if already_open else port


def _window_open(debug_port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/version", timeout=2).read()
        return True
    except OSError:
        return False


def _any_window_port() -> int | None:
    """The debugging port of a Meal Planner window that's open now, if any. A window
    opened while this one was closing is a new browser process with its own port."""
    import re

    from .sources.heb_session import _NO_WINDOW
    if os.name == "nt":
        script = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*"
                  f"{WINDOW_PROFILE}*' -and $_.CommandLine -notlike '*--type=*' }} | "
                  "ForEach-Object { $_.CommandLine }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=30, **_NO_WINDOW).stdout
    else:
        out = subprocess.run(["pgrep", "-af", str(WINDOW_PROFILE)], capture_output=True, text=True).stdout
    for m in re.finditer(r"--remote-debugging-port=(\d+)", out):
        if _window_open(int(m.group(1))):
            return int(m.group(1))
    return None


def _watch(debug_port: int, server) -> None:
    """Stop the server once no Meal Planner window is open."""
    for _ in range(60):                                  # wait for the window to come up
        if _window_open(debug_port):
            break
        time.sleep(0.5)
    misses = 0
    while not server.should_exit:
        misses = 0 if _window_open(debug_port) else misses + 1
        if misses >= 2:
            # Closed and reopened quickly: the new window found this server still
            # running and used it, so follow that window instead of stopping.
            other = _any_window_port()
            if other:
                logging.info("window reopened; following it")
                debug_port, misses = other, 0
            else:
                logging.info("window closed; stopping")
                server.should_exit = True
        time.sleep(2)


def _server_is_current(url: str) -> bool:
    """Whether the server already running has today's code (not one started before
    an update, which would answer new pages with "Not Found")."""
    import json

    from .web import code_version
    try:
        with urllib.request.urlopen(f"{url}/api/version", timeout=3) as r:
            return json.loads(r.read()).get("code") == code_version()
    except OSError:                                       # 404: from before versions existed
        return False


def _stop_old_server(port: int) -> bool:
    """Stop the planner server listening on `port`, if it is one (never anything else)."""
    if os.name != "nt":
        return False
    from .sources.heb_session import _NO_WINDOW
    script = (f"$p = (Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue).OwningProcess; "
              "foreach ($id in $p) { $c = (Get-CimInstance Win32_Process -Filter \"ProcessId=$id\").CommandLine; "
              "if ($c -like '*mealagent*') { Stop-Process -Id $id -Force; 'stopped' } }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True,
                         text=True, timeout=30, **_NO_WINDOW).stdout
    for _ in range(50):
        if not _listening(port):
            return "stopped" in out
        time.sleep(0.1)
    return False


def main() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:          # pythonw: no console to write to
        sys.stdout = sys.stderr = open(LOG, "a", encoding="utf-8", buffering=1)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    url = f"http://127.0.0.1:{PORT}"

    restarted = False
    if _listening(PORT):
        if _server_is_current(url):                       # already running: just show it
            logging.info("server already running at %s", url)
            open_window(url)
            return
        logging.info("server running older code; restarting it")
        if not _stop_old_server(PORT):
            open_window(url)                              # not ours to stop; show what's there
            return
        restarted = True

    import uvicorn

    from . import cli  # noqa: F401  (loads .env, as the commands do)
    from .web import create_app

    server = uvicorn.Server(uvicorn.Config(create_app(PORT), host="127.0.0.1", port=PORT,
                                           log_level="warning"))

    def show():
        for _ in range(100):                              # once the server answers
            if _listening(PORT):
                break
            time.sleep(0.1)
        # After a restart, keep the window that's open rather than adding another.
        # Otherwise a window that was already open (its server had stopped) is
        # reused by the browser; watch that one.
        debug_port = (restarted and _any_window_port()) or open_window(url) or _any_window_port()
        if debug_port:
            _watch(debug_port, server)

    threading.Thread(target=show, daemon=True).start()
    logging.info("serving %s", url)
    server.run()
    logging.info("stopped")


if __name__ == "__main__":
    main()
