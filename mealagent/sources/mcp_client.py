"""Minimal synchronous wrapper around an MCP server spoken to over stdio.

Both integrations are existing community MCP servers, so the agent talks to
them as an MCP client instead of reimplementing HEB's GraphQL or NYT's JSON
endpoints. Their tool names and argument names aren't stable contracts, so
they're configurable from the environment (see .env.example).
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
import threading
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def find_exe(name: str) -> str | None:
    """Find a server program on PATH, or next to this Python (the venv's Scripts
    folder), so the app works without activating the venv first."""
    return shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))


class MCPServer:
    """The connection lives in one long-running task on a background event loop,
    because the stdio client's cancel scopes must be entered and exited in the
    same task. Tool calls are submitted to that loop from the caller's thread."""

    def __init__(self, command: str, env: dict[str, str] | None = None):
        parts = [a.strip('"') for a in shlex.split(command, posix=os.name != "nt")]  # keep Windows backslashes
        self.params = StdioServerParameters(command=find_exe(parts[0]) or parts[0], args=parts[1:], env=env)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._ready: asyncio.Future | None = None
        self._stop: asyncio.Event | None = None
        self._runner = None
        self.session: ClientSession | None = None

    def __enter__(self):
        self._thread.start()
        self._ready = asyncio.run_coroutine_threadsafe(self._make_future(), self._loop).result()
        self._runner = asyncio.run_coroutine_threadsafe(self._run(), self._loop)
        try:
            asyncio.run_coroutine_threadsafe(self._wait_ready(), self._loop).result()
        except BaseException:
            self._shutdown()
            raise
        return self

    def __exit__(self, *exc):
        self._loop.call_soon_threadsafe(self._stop.set)
        try:
            self._runner.result(timeout=15)
        except Exception:
            pass
        self._shutdown()

    def _shutdown(self):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()

    async def _make_future(self):
        self._stop = asyncio.Event()
        return self._loop.create_future()

    async def _wait_ready(self):
        await asyncio.shield(self._ready)

    async def _run(self):
        try:
            async with stdio_client(self.params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self.session = session
                    self._ready.set_result(True)
                    await self._stop.wait()
        except BaseException as e:
            if not self._ready.done():
                self._ready.set_exception(e if isinstance(e, Exception) else RuntimeError(str(e)))
            else:
                raise

    def _sync(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def tools(self) -> list[str]:
        res = self._sync(self.session.list_tools())
        return [t.name for t in res.tools]

    def call(self, tool: str, **args):
        """Call a tool and return its result as parsed JSON when possible, else text.
        A failure the server reports in its result raises (see check)."""
        return check(tool, self.call_raw(tool, **args))

    def call_raw(self, tool: str, **args):
        """call() without check(), for results that mix successes and failures."""
        res = self._sync(self.session.call_tool(tool, args))
        text = "".join(getattr(c, "text", "") for c in res.content)
        if res.isError:
            raise ToolError(f"{tool} failed: {text[:500]}")
        out = res.structuredContent if getattr(res, "structuredContent", None) else None
        if out is None:
            try:
                out = json.loads(text)
            except json.JSONDecodeError:
                return text
        return out


class ToolError(RuntimeError):
    """The server ran the tool and reported a failure (a site change, a bad request)."""


class AuthRequired(RuntimeError):
    """The server needs you to log in (see `mealagent login`)."""


def check(tool: str, out):
    """Both servers report failures as normal results ({"error": ...} or
    {"auth_required": true}) rather than MCP errors; turn those into exceptions
    so they aren't mistaken for empty results."""
    if isinstance(out, dict):
        if out.get("auth_required") or out.get("error") == "auth_required":
            raise AuthRequired(f"{tool}: login required. {out.get('message', '')}".strip())
        if out.get("error"):
            err = out["error"]
            msg = out.get("message") or (err if isinstance(err, str) else "unknown error")
            code = out.get("code") or (err if isinstance(err, str) and err != msg else None)
            raise ToolError(f"{tool} failed{f' ({code})' if code else ''}: {msg}")
    return out
