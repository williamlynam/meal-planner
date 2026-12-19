"""HEB via the community texas-grocery-mcp server
(github.com/mgwalkerjr95/texas-grocery-mcp).

Product search works without login but needs a store (chosen on the page's Settings,
or HEB_STORE_ID in .env). Cart reads and writes need an HEB session,
created once with `mealagent login heb`, which opens your own Chrome or Edge for
you to sign in (see heb_session.py for why).

Nothing here writes to the cart without an explicit approve step in the CLI.
"""
from __future__ import annotations

import json
import os
import re
import sys
from fractions import Fraction

from .. import db, llm, units
from ..optimizer import Package
from .mcp_client import AuthRequired, MCPServer, ToolError, check

# texas-grocery-mcp, started through heb_server.py for its bot-check fix.
CMD = os.environ.get("HEB_MCP_COMMAND") or f'"{sys.executable}" -m mealagent.sources.heb_server'
T_SEARCH = os.environ.get("HEB_TOOL_SEARCH", "product_search")
T_CART_GET = os.environ.get("HEB_TOOL_CART_GET", "cart_get")
T_CART_ADD_MANY = os.environ.get("HEB_TOOL_CART_ADD_MANY", "cart_add_many")
T_SESSION_STATUS = os.environ.get("HEB_TOOL_SESSION_STATUS", "session_status")
STORE_ID = os.environ.get("HEB_STORE_ID")                 # used until you choose one in Settings

PICK_SYSTEM = """You choose the best H-E-B product for a recipe ingredient. The
recipe_line is what the recipe asks for; the product must be that food.
Prefer: the plain/standard version, H-E-B store brand when equivalent, the
smallest package that covers the need, fresh over prepared. Avoid organic,
specialty or multipacks unless the ingredient asks for them.
Return ONLY JSON: {"index": <int into products>, "pkg_qty": <number>,
"pkg_unit": <g|kg|oz|lb|ml|l|fl oz|ea|bunch|can|head|package>, "reason": <short>}
pkg_qty/pkg_unit is the size of ONE unit you'd add to the cart, read from the
product name or size field (e.g. "15 oz can" -> 1 can; "1 lb bag" -> 1 lb;
"Fresh Cilantro, 1 bunch" -> 1 bunch).
If no product is this ingredient (a different food, not just another brand or
size), return {"index": -1, "reason": <short>}."""

PICK_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["index", "pkg_qty", "pkg_unit", "reason"],
               "properties": {"index": {"type": "integer"}, "pkg_qty": {"type": ["number", "null"]},
                              "pkg_unit": {"type": ["string", "null"]}, "reason": {"type": "string"}}}


def _renew() -> None:
    """Renew HEB's bot token in your browser if it's about to expire. It only lasts
    about 13 minutes and the server re-reads it on every call, so long runs call
    this before each request; it does nothing while the token is still good."""
    from . import heb_session
    try:
        heb_session.fresh()
    except Exception:
        pass                                              # not signed in yet, or no Chrome/Edge


def store() -> dict | None:
    """Your usual store: the one chosen in Settings ({"id", "name", "street", ...}), else
    .env's HEB_STORE_ID (just {"id"}), else None."""
    conn = db.connect()
    try:
        return db.setting(conn, "heb_store") or ({"id": STORE_ID} if STORE_ID else None)
    finally:
        conn.close()


def store_id() -> str | None:
    return (store() or {}).get("id")


def server() -> MCPServer:
    from . import heb_session
    _renew()
    env = {**os.environ,
           # The server's own refresh uses a bundled Chromium that heb.com blocks;
           # heb_session does it in your real browser instead.
           "AUTO_REFRESH_ENABLED": "false", "AUTO_REFRESH_ON_STARTUP": "false",
           "AUTH_STATE_PATH": str(heb_session.AUTH_PATH)}
    if mine := store_id():
        env["HEB_DEFAULT_STORE"] = mine                  # the server's own setting
    return MCPServer(CMD, env=env)


def _products(res) -> list[dict]:
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for k in ("products", "results", "items", "data"):
            if isinstance(res.get(k), list):
                return res[k]
    return []


def _price(p: dict) -> float | None:
    for k in ("price", "current_price", "salePrice", "listPrice"):
        v = p.get(k)
        if isinstance(v, dict):
            v = v.get("amount") or v.get("value")
        if v is not None:
            m = re.search(r"\d+(?:\.\d+)?", str(v))
            if m:
                return float(m.group())
    return None


def search(srv: MCPServer, query: str, limit: int = 8) -> list[dict]:
    args = {"query": query, "limit": limit, "fields": ["standard"]}   # standard adds brand and size
    if mine := store_id():
        args["store_id"] = mine
    _renew()
    res = srv.call(T_SEARCH, **args)
    products = _products(res)
    if not products and isinstance(res, dict) and res.get("auth_required_for_full_data"):
        # Signed out, the server falls back to search suggestions, which come back
        # empty when HEB changes its site; that is a sign-in problem, not "no products".
        raise AuthRequired("HEB search needs you signed in: run `mealagent login heb`")
    return products[:limit]


SIZE_RE = re.compile(r"(\d+/\d+|\d*\.?\d+)\s*(fl\.? oz|oz|lbs?|kg|g|ml|l|gal|qt|pt|ct|count|each|ea|"
                     r"bunch|bundle|can|head)\b", re.I)
UNIT_ALIASES = {"bundle": "bunch", "gal": "gallon", "qt": "quart", "pt": "pint", "lbs": "lb", "fl. oz": "fl oz", "ct": "ea", "count": "ea", "each": "ea"}


def product_url(product_id: str, name: str | None = None) -> str:
    """The product's page on heb.com (any name slug works; the id picks the product)."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "product").lower()).strip("-") or "product"
    return f"https://www.heb.com/product-detail/{slug}/{product_id}"


def _size_from(p: dict) -> tuple[float, str] | None:
    """Read one package's size from the product's size field or name, if either says."""
    for text in (p.get("size"), p.get("name")):
        m = SIZE_RE.search(str(text or ""))
        if m:
            unit = m.group(2).lower()
            return float(Fraction(m.group(1))), UNIT_ALIASES.get(unit, unit)
    if re.search(r"(,|\bper)\s*lb\s*$", str(p.get("name") or ""), re.I):
        return 1.0, "lb"                                 # "Salmon Fillet, lb": priced per pound
    return None


def _parse_pick(text: str, n: int) -> dict | None:
    """The model's {"index", "pkg_qty", "pkg_unit"} reply, or None if it's unusable."""
    try:
        pick = json.loads(text[text.find("{"): text.rfind("}") + 1])
        i = int(pick["index"])
        if i == -1:                                   # the model says nothing fits
            return {"index": -1, "reason": pick.get("reason", "")}
        qty = float(pick["pkg_qty"])
        if not (0 <= i < n and qty > 0 and pick.get("pkg_unit")):
            return None
        return {**pick, "index": i, "pkg_qty": qty}
    except (ValueError, KeyError, TypeError):
        return None


def choose_product(srv: MCPServer, item: str, need_desc: str, recipe_line: str = "") -> dict | None:
    """Search HEB and have the model pick a product and read its package size.

    If the model's reply can't be read (small local models sometimes return
    nothing), it asks once more, then takes the first search result and reads
    its size from the product's size field."""
    products = search(srv, item)
    if not products:
        return None
    slim = [{k: p.get(k) for k in ("name", "brand", "size", "unit", "price", "description")
             if p.get(k) is not None} for p in products]
    # The recipe's own line says what the short name can't ("minced dried onion",
    # "a can of full-fat coconut milk").
    prompt = json.dumps({"ingredient": item, "recipe_line": recipe_line, "needed": need_desc,
                         "products": slim})
    pick = None
    reply_as = True if llm.PROVIDER == "ollama" else PICK_SCHEMA
    for _ in range(2):
        pick = _parse_pick(llm.complete(PICK_SYSTEM, prompt, max_tokens=500, json_mode=reply_as),
                           len(products))
        if pick:
            break
    if not pick:
        qty, unit = _size_from(products[0]) or (1.0, "ea")
        pick = {"index": 0, "pkg_qty": qty, "pkg_unit": unit,
                "reason": "model reply unreadable; took the top search result"}
    if pick["index"] == -1:
        return None
    p = products[pick["index"]]
    stated = _size_from(p)
    # The label beats the model's reading of it ("1.5 oz" read as 1 oz), but keep the
    # model's unit when it chose a different one on purpose ("15 oz" -> 1 can,
    # "Yellow Onion, Avg. 0.6 lb" -> 1 ea).
    unit = units.canon(pick["pkg_unit"])
    known = unit in units.MASS or unit in units.VOLUME or unit in units.COUNT
    if stated and (not known or units.same_dimension(unit, stated[1])):   # or it wrote "32 oz"
        pick["pkg_qty"], pick["pkg_unit"] = stated
    elif not known:
        pick["pkg_qty"], pick["pkg_unit"] = 1.0, "ea"
    elif unit in units.COUNT and not (stated and units.same_dimension(unit, stated[1])):
        # Models copy the recipe's need into the size ("3 cans" for one 15 oz can).
        # Without a count on the label, one package is one of them.
        pick["pkg_qty"] = 1.0
    return {
        "product_id": str(p.get("product_id") or p.get("id") or p.get("productId")),
        "sku_id": str(p.get("sku") or p.get("sku_id") or p.get("skuId") or "") or None,
        "name": p.get("name"),
        "pkg_qty": pick["pkg_qty"],
        "pkg_unit": pick["pkg_unit"],
        "price": _price(p),
        "reason": pick.get("reason", ""),
    }


def package_from_pref(row, perishable: bool) -> Package | None:
    if row is None or row["pkg_qty"] is None:
        return None
    return Package(row["pkg_qty"], row["pkg_unit"], row["price"], perishable)


def cart_contents(srv: MCPServer) -> list[dict]:
    _renew()
    return _products(srv.call(T_CART_GET))


def cart_add_many(srv: MCPServer, items: list[dict]) -> dict:
    """items: [{"product_id", "sku_id", "quantity"}]. Requires an authenticated session.
    Returns {"added": [product ids], "failed": [{"product_id", "error"}, ...]}: the
    server adds item by item, so some can fail while others are already in the cart.

    The server previews unless confirm=True. Only call this after the user has
    approved the list (the `cart` command asks first)."""
    _renew()
    res = srv.call_raw(T_CART_ADD_MANY, items=items, confirm=True)
    if isinstance(res, dict) and res.get("code") == "PARTIAL_FAILURE":
        return {"added": [str(i["product_id"]) for i in res.get("added", [])],
                "failed": [{"product_id": str(f["product_id"]), "error": f.get("error", "")}
                           for f in res.get("failed", [])]}
    check(T_CART_ADD_MANY, res)
    done = res.get("added") if isinstance(res, dict) and res.get("added") is not None else items
    return {"added": [str(i["product_id"]) for i in done], "failed": []}


def session_status(srv: MCPServer) -> object:
    return srv.call(T_SESSION_STATUS)
