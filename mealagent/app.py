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
    subprocess.Popen([_browser_exe(), f"--app={url}", f"--user-data-dir={WINDOW_PROFILE}",
                      f"--remote-debugging-port={port}", "--no-first-run",
                      "--no-default-browser-check", "--window-size=1280,900"])
    return None if already_open else port


def _window_open(debug_port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/version", timeout=2).read()
        return True
    except OSError:
        return False


def _watch(debug_port: int, server) -> None:
    """Stop the server once the window has been closed."""
    for _ in range(60):                                  # wait for the window to come up
        if _window_open(debug_port):
            break
        time.sleep(0.5)
    misses = 0
    while not server.should_exit:
        misses = 0 if _window_open(debug_port) else misses + 1
        if misses >= 2:
            logging.info("window closed; stopping")
            server.should_exit = True
        time.sleep(2)


def main() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:          # pythonw: no console to write to
        sys.stdout = sys.stderr = open(LOG, "a", encoding="utf-8", buffering=1)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    url = f"http://127.0.0.1:{PORT}"

    if _listening(PORT):                                  # already running: just show it
        logging.info("server already running at %s", url)
        open_window(url)
        return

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
        debug_port = open_window(url)
        if debug_port:
            _watch(debug_port, server)

    threading.Thread(target=show, daemon=True).start()
    logging.info("serving %s", url)
    server.run()
    logging.info("stopped")


if __name__ == "__main__":
    main()
