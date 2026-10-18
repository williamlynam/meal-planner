"""Tiny stdio MCP server used to test the client end to end."""
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("echo")


@mcp.tool()
def echo(text: str) -> dict:
    return {"text": text}


@mcp.tool()
def needs_login() -> dict:
    return {"auth_required": True, "message": "Login required"}


if __name__ == "__main__":
    mcp.run()
