"""What the planner needs to run on a home server instead of your own computer:
an optional password, since your whole network can reach it, and a way to see the HEB window.

The server has no monitor, so its browser runs on a virtual one (docker/entrypoint.sh
starts it). While an HEB window is open for you to sign in, the page shows that screen:
noVNC in your browser talks to `relay` here, which passes the bytes to the screen's VNC
port. That port only listens inside the container, and the relay only runs for someone
who may use the planner, while such a window is open.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from starlette.websockets import WebSocket, WebSocketDisconnect

COOKIE = "mealagent"
VNC_PORT = int(os.environ.get("MEALAGENT_VNC_PORT") or 0)      # 0: no virtual screen, use real windows
NOVNC = Path(os.environ.get("MEALAGENT_NOVNC") or "/usr/share/novnc")
_one_try = threading.Lock()


def home_address(host: str | None) -> bool:
    """Whether a Host header names this server the way a home network does: an IP
    address, a plain name ("homelab"), or a local ending ("homelab.lan"). Without a
    password this is what stops a website you visit from pointing its own name at this
    server (DNS rebinding) and using the planner through your browser: such a site has
    a public name. Add a public name you use yourself to MEALAGENT_HOSTS."""
    name = (host or "").lower()
    name = name[1:].partition("]")[0] if name.startswith("[") else name.partition(":")[0]
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    mine = [h.strip().lower() for h in os.environ.get("MEALAGENT_HOSTS", "").split(",")]
    return "." not in name or name in mine or name.endswith(
        (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain"))


def token(password: str) -> str:
    """The sign-in cookie. It's derived from the password, so changing the password
    signs every device out and restarting the server signs none out."""
    return hmac.new(password.encode(), b"mealagent sign-in", hashlib.sha256).hexdigest()


def signed_in(cookie: str | None, password: str) -> bool:
    return hmac.compare_digest((cookie or "").encode(), token(password).encode())


def password_ok(given: str, password: str) -> bool:
    """Check a password. Wrong ones take a second each, one at a time, to stop guessing."""
    with _one_try:
        if hmac.compare_digest(given.encode(), password.encode()):
            return True
        time.sleep(1)
        return False


async def relay(ws: WebSocket, allowed: Callable[[], bool]) -> None:
    """Connect the page to the virtual screen for as long as `allowed()` says."""
    if not allowed():
        await ws.close(code=1008)
        return
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", VNC_PORT)
    except OSError:
        await ws.close(code=1011)
        return
    protocols = ws.scope.get("subprotocols") or []
    await ws.accept(subprotocol="binary" if "binary" in protocols else None)

    async def to_screen():
        while True:
            writer.write(await ws.receive_bytes())
            await writer.drain()

    async def to_page():
        while data := await reader.read(65536):
            await ws.send_bytes(data)

    async def watch():
        while allowed():
            await asyncio.sleep(1)

    tasks = [asyncio.create_task(t()) for t in (to_screen, to_page, watch)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass                                         # the page closed it first
