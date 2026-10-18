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
from contextlib import AsyncExitStack

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class MCPServer:
    def __init__(self, command: str, env: dict[str, str] | None = None):
        parts = [a.strip('"') for a in shlex.split(command, posix=os.name != "nt")]  # keep Windows backslashes
        self.params = StdioServerParameters(command=parts[0], args=parts[1:], env=env)
        self._loop = asyncio.new_event_loop()
        self._stack: AsyncExitStack | None = None
        self.session: ClientSession | None = None

    def __enter__(self):
        self._loop.run_until_complete(self._open())
        return self

    def __exit__(self, *exc):
        self._loop.run_until_complete(self._stack.aclose())
        self._loop.close()

    async def _open(self):
        self._stack = AsyncExitStack()
        read, write = await self._stack.enter_async_context(stdio_client(self.params))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()

    def tools(self) -> list[str]:
        res = self._loop.run_until_complete(self.session.list_tools())
        return [t.name for t in res.tools]

    def call(self, tool: str, **args):
        """Call a tool and return its result as parsed JSON when possible, else text."""
        res = self._loop.run_until_complete(self.session.call_tool(tool, args))
        if getattr(res, "structuredContent", None):
            return res.structuredContent
        text = "".join(getattr(c, "text", "") for c in res.content)
        if res.isError:
            raise RuntimeError(f"{tool} failed: {text[:500]}")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
