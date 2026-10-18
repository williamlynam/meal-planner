"""HEB via the community texas-grocery-mcp server
(github.com/mgwalkerjr95/texas-grocery-mcp).

Product search works without login but needs a store (HEB_STORE_ID; find yours
with `mealagent stores <zip>`). Cart reads and writes need an HEB session,
created once with `mealagent login heb`, which opens your own Chrome or Edge for
you to sign in (see heb_session.py for why).

Nothing here writes to the cart without an explicit approve step in the CLI.
"""
from __future__ import annotations

import json
import os
import re

from .. import llm, units
from ..optimizer import Package
from .mcp_client import AuthRequired, MCPServer

CMD = os.environ.get("HEB_MCP_COMMAND", "texas-grocery-mcp")
T_SEARCH = os.environ.get("HEB_TOOL_SEARCH", "product_search")
T_CART_GET = os.environ.get("HEB_TOOL_CART_GET", "cart_get")
T_CART_ADD_MANY = os.environ.get("HEB_TOOL_CART_ADD_MANY", "cart_add_many")
T_STORES = os.environ.get("HEB_TOOL_STORES", "store_search")
T_SESSION_STATUS = os.environ.get("HEB_TOOL_SESSION_STATUS", "session_status")
STORE_ID = os.environ.get("HEB_STORE_ID")                 # your usual store

PICK_SYSTEM = """You choose the best H-E-B product for a recipe ingredient.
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


def server() -> MCPServer:
    from . import heb_session
    try:
        heb_session.fresh()                               # renew HEB's bot token in your browser
    except Exception:
        pass                                              # not signed in yet, or no Chrome/Edge
    env = {**os.environ,
           # The server's own refresh uses a bundled Chromium that heb.com blocks;
           # heb_session does it in your real browser instead.
           "AUTO_REFRESH_ENABLED": "false", "AUTO_REFRESH_ON_STARTUP": "false",
           "AUTH_STATE_PATH": str(heb_session.AUTH_PATH)}
    if STORE_ID:
        env.setdefault("HEB_DEFAULT_STORE", STORE_ID)        # the server's own setting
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
    if STORE_ID:
        args["store_id"] = STORE_ID
    res = srv.call(T_SEARCH, **args)
    products = _products(res)
    if not products and isinstance(res, dict) and res.get("auth_required_for_full_data"):
        # Signed out, the server falls back to search suggestions, which come back
        # empty when HEB changes its site; that is a sign-in problem, not "no products".
        raise AuthRequired("HEB search needs you signed in: run `mealagent login heb`")
    return products[:limit]


SIZE_RE = re.compile(r"(\d*\.?\d+)\s*(fl\.? oz|oz|lbs?|kg|g|ml|l|ct|count|each|ea|bunch|bundle|can|head)\b", re.I)
UNIT_ALIASES = {"bundle": "bunch", "lbs": "lb", "fl. oz": "fl oz", "ct": "ea", "count": "ea", "each": "ea"}


def _size_from(p: dict) -> tuple[float, str] | None:
    """Read one package's size from the product's size field or name, if either says."""
    for text in (p.get("size"), p.get("name")):
        m = SIZE_RE.search(str(text or ""))
        if m:
            unit = m.group(2).lower()
            return float(m.group(1)), UNIT_ALIASES.get(unit, unit)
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


def choose_product(srv: MCPServer, item: str, need_desc: str) -> dict | None:
    """Search HEB and have the model pick a product and read its package size.

    If the model's reply can't be read (small local models sometimes return
    nothing), it asks once more, then takes the first search result and reads
    its size from the product's size field."""
    products = search(srv, item)
    if not products:
        return None
    slim = [{k: p.get(k) for k in ("name", "brand", "size", "unit", "price", "description")
             if p.get(k) is not None} for p in products]
    prompt = json.dumps({"ingredient": item, "needed": need_desc, "products": slim})
    pick = None
    for _ in range(2):
        pick = _parse_pick(llm.complete(PICK_SYSTEM, prompt, max_tokens=500, json_mode=True),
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
    if stated and units.same_dimension(pick["pkg_unit"], stated[1]):
        pick["pkg_qty"], pick["pkg_unit"] = stated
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
    return _products(srv.call(T_CART_GET))


def cart_add_many(srv: MCPServer, items: list[dict]) -> object:
    """items: [{"product_id", "sku_id", "quantity"}]. Requires an authenticated session.

    The server previews unless confirm=True. Only call this after the user has
    approved the list (the `cart` command asks first)."""
    return srv.call(T_CART_ADD_MANY, items=items, confirm=True)


def stores(srv: MCPServer, address: str, radius_miles: int = 10) -> list[dict]:
    res = srv.call(T_STORES, address=address, radius_miles=radius_miles)
    return res.get("stores", []) if isinstance(res, dict) else []


def session_status(srv: MCPServer) -> object:
    return srv.call(T_SESSION_STATUS)
