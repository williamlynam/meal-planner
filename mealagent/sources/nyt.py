"""NYT Cooking via the community nyt-cooking-mcp server
(github.com/bramboe/nyt-cooking-mcp).

Search and full recipes need no login. Your saved recipe box needs your NYT-S
cookie and regi_id, stored once with `mealagent login nyt` (or set
NYT_S_COOKIE / NYT_USER_ID). Keep request volume personal-scale.
"""
from __future__ import annotations

import os
import re

from .mcp_client import MCPServer

CMD = os.environ.get("NYT_MCP_COMMAND", "nyt-cooking-mcp")
T_SEARCH = os.environ.get("NYT_TOOL_SEARCH", "search_recipes")
T_GET = os.environ.get("NYT_TOOL_GET", "get_recipe")
T_SAVED = os.environ.get("NYT_TOOL_SAVED", "list_saved_recipes")
T_LOGIN = os.environ.get("NYT_TOOL_LOGIN", "login")
T_AUTH = os.environ.get("NYT_TOOL_AUTH", "auth_status")


def server() -> MCPServer:
    env = {**os.environ}
    return MCPServer(CMD, env=env)


def _first(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def _minutes(v) -> int | None:
    if isinstance(v, dict):                                  # {"total": "1 hour", "prep": ...}
        v = v.get("total") or v.get("cook")
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):                                   # "1 hour 15 minutes" / "PT1H15M"
        h = re.search(r"(\d+)\s*(?:h|hour)", v, re.I)
        m = re.search(r"(\d+)\s*(?:m(?!o)|min)", v, re.I)
        if h or m:
            return int(h.group(1) if h else 0) * 60 + int(m.group(1) if m else 0)
    return None


def _ingredient_lines(raw) -> list[str]:
    """NYT groups ingredients ('For the sauce'); flatten to plain lines."""
    out = []
    for x in raw or []:
        if isinstance(x, str):
            out.append(x)
        elif isinstance(x, dict) and ("ingredients" in x or "items" in x):
            out += _ingredient_lines(x.get("ingredients") or x.get("items"))
        elif isinstance(x, dict):
            qty = _first(x, "quantity", "qty", default="")
            text = _first(x, "text", "name", "ingredient", default="")
            out.append(f"{qty} {text}".strip())
    return [l for l in out if l]


def to_recipe(d: dict) -> dict:
    """Map whatever shape the server returns onto our recipe dict."""
    d = d.get("recipe", d) if isinstance(d, dict) else d
    tags = _first(d, "tags", "keywords", default=[])
    if isinstance(tags, dict):
        tags = [t for v in tags.values() for t in (v if isinstance(v, list) else [v])]
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    servings = _first(d, "servings", "yield", "recipeYield")
    m = re.search(r"\d+(?:\.\d+)?", str(servings)) if servings else None
    return {
        "id": str(_first(d, "id", "recipe_id", "recipeId")),
        "title": _first(d, "title", "name", default="(untitled)"),
        "url": _first(d, "url", "link"),
        "servings": float(m.group()) if m else None,
        "total_minutes": _minutes(_first(d, "total_time", "totalTime", "time", "cookingTime")),
        "tags": [str(t).lower() for t in tags][:20],
        "ingredient_lines": _ingredient_lines(
            _first(d, "ingredients", "ingredient_groups", "recipeIngredient", default=[])),
    }


def _items(res) -> list[dict]:
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for k in ("results", "recipes", "items", "data"):
            if isinstance(res.get(k), list):
                return res[k]
    return []


def list_saved(srv: MCPServer, pages: int = 5) -> list[dict]:
    out = []
    for page in range(1, pages + 1):
        res = srv.call(T_SAVED, page=page)
        batch = _items(res)
        if not batch:
            break
        out += batch
        if isinstance(res, dict) and res.get("total") and len(out) >= res["total"]:
            break
    return out


def login(srv: MCPServer, nyt_s_cookie: str, user_id: str) -> object:
    return srv.call(T_LOGIN, nyt_s_cookie=nyt_s_cookie, user_id=user_id)


def auth_status(srv: MCPServer) -> object:
    return srv.call(T_AUTH)


def search(srv: MCPServer, query: str) -> list[dict]:
    return _items(srv.call(T_SEARCH, query=query))


def get(srv: MCPServer, recipe_id: str) -> dict:
    return to_recipe(srv.call(T_GET, recipe_id=str(recipe_id)))
