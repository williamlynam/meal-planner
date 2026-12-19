"""NYT Cooking via the community nyt-cooking-mcp server
(github.com/bramboe/nyt-cooking-mcp).

Search and full recipes need no login. Your saved recipe box needs your NYT-S
cookie and regi_id, which signing in from the page stores (nyt_session.py), or
set NYT_S_COOKIE / NYT_USER_ID. Keep request volume personal-scale.
"""
from __future__ import annotations

import os
import re
import sys

from .mcp_client import MCPServer

# nyt-cooking-mcp, started through nyt_server.py so recipes come with their photo. Its
# plain name means the same, since .env files made before that have it.
CMD = os.environ.get("NYT_MCP_COMMAND") or "nyt-cooking-mcp"
if CMD == "nyt-cooking-mcp":
    CMD = f'"{sys.executable}" -m mealagent.sources.nyt_server'
T_SEARCH = os.environ.get("NYT_TOOL_SEARCH", "search_recipes")
T_GET = os.environ.get("NYT_TOOL_GET", "get_recipe")
T_SAVED = os.environ.get("NYT_TOOL_SAVED", "list_saved_recipes")
T_LOGIN = os.environ.get("NYT_TOOL_LOGIN", "login")
T_AUTH = os.environ.get("NYT_TOOL_AUTH", "auth_status")


def server(extra_env: dict[str, str] | None = None) -> MCPServer:
    env = {**os.environ, **(extra_env or {})}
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


def _name(v) -> str | None:
    """An author as text: "Ali Slagle", {"name": ...} or a list of either."""
    if isinstance(v, list):
        names = [n for n in (_name(x) for x in v) if n]
        return ", ".join(names) or None
    if isinstance(v, dict):
        v = v.get("name")
    return str(v).strip() or None if v else None


def _image(v) -> str | None:
    """An image URL from a string, {"url": ...} or a list (the first, usually largest)."""
    if isinstance(v, list):
        return next((u for u in (_image(x) for x in v) if u), None)
    if isinstance(v, dict):
        v = v.get("url") or v.get("contentUrl")
    return v if isinstance(v, str) and v.startswith("http") else None


def _rating(v) -> dict:
    """{"rating": 4.2, "rating_count": 20860} from NYT's or schema.org's shape."""
    if not isinstance(v, dict):
        return {"rating": None, "rating_count": None}
    avg = v.get("average", v.get("ratingValue"))
    count = v.get("count", v.get("ratingCount", v.get("reviewCount")))
    try:
        return {"rating": round(float(avg), 1) if avg not in (None, "") else None,
                "rating_count": int(float(count)) if count not in (None, "") else None}
    except (TypeError, ValueError):
        return {"rating": None, "rating_count": None}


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
        "author": _name(_first(d, "author", "byline")),
        "image": _image(_first(d, "image", "image_url", "thumbnail", "thumbnailUrl")),
        **_rating(_first(d, "rating", "aggregateRating")),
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
    return list_all_saved(srv, pages)[0]


def list_all_saved(srv: MCPServer, max_pages: int = 50) -> tuple[list[dict], bool]:
    """(your saved recipes, whether that's all of them). Only a complete list can say
    a recipe is no longer saved."""
    out = []
    for page in range(1, max_pages + 1):
        res = srv.call(T_SAVED, page=page)
        batch = _items(res)
        if not batch:
            return out, True
        out += batch
        if isinstance(res, dict) and res.get("total") and len(out) >= res["total"]:
            return out, True
    return out, False


def login(srv: MCPServer, nyt_s_cookie: str, user_id: str) -> object:
    return srv.call(T_LOGIN, nyt_s_cookie=nyt_s_cookie, user_id=user_id)


def auth_status(srv: MCPServer) -> object:
    return srv.call(T_AUTH)


def search(srv: MCPServer, query: str) -> list[dict]:
    return _items(srv.call(T_SEARCH, query=query))


def get(srv: MCPServer, recipe_id: str) -> dict:
    return to_recipe(srv.call(T_GET, recipe_id=str(recipe_id)))
