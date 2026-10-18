"""HEB via the community texas-grocery-mcp server.

Product search works without login. Cart writes need an authenticated HEB
session (the server handles it with Playwright), and HEB's bot check expires
roughly every 11 minutes, so do cart writes in one burst right after login.

Nothing here writes to the cart without an explicit approve step in the CLI.
"""
from __future__ import annotations

import json
import os
import re

from ..optimizer import Package
from .mcp_client import MCPServer

CMD = os.environ.get("HEB_MCP_COMMAND", "texas-grocery-mcp")
T_SEARCH = os.environ.get("HEB_TOOL_SEARCH", "product_search")
T_CART_GET = os.environ.get("HEB_TOOL_CART_GET", "cart_get")
T_CART_ADD_MANY = os.environ.get("HEB_TOOL_CART_ADD_MANY", "cart_add_many")
STORE_ID = os.environ.get("HEB_STORE_ID")                 # your usual store
MODEL = os.environ.get("MEALAGENT_MODEL", "claude-sonnet-5-5")

PICK_SYSTEM = """You choose the best H-E-B product for a recipe ingredient.
Prefer: the plain/standard version, H-E-B store brand when equivalent, the
smallest package that covers the need, fresh over prepared. Avoid organic,
specialty or multipacks unless the ingredient asks for them.
Return ONLY JSON: {"index": <int into products>, "pkg_qty": <number>,
"pkg_unit": <g|kg|oz|lb|ml|l|fl oz|ea|bunch|can|head|package>, "reason": <short>}
pkg_qty/pkg_unit is the size of ONE unit you'd add to the cart, read from the
product name or size field (e.g. "15 oz can" -> 1 can; "1 lb bag" -> 1 lb;
"Fresh Cilantro, 1 bunch" -> 1 bunch)."""


def server() -> MCPServer:
    return MCPServer(CMD, env={**os.environ})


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
    args = {"query": query, "limit": limit}
    if STORE_ID:
        args["store_id"] = STORE_ID
    return _products(srv.call(T_SEARCH, **args))[:limit]


def choose_product(srv: MCPServer, item: str, need_desc: str) -> dict | None:
    """Search HEB and have Claude pick a product and read its package size."""
    products = search(srv, item)
    if not products:
        return None
    import anthropic

    slim = [{k: p.get(k) for k in ("name", "brand", "size", "unit", "price", "description")
             if p.get(k) is not None} for p in products]
    msg = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=300, system=PICK_SYSTEM,
        messages=[{"role": "user", "content": json.dumps(
            {"ingredient": item, "needed": need_desc, "products": slim})}])
    text = msg.content[0].text
    pick = json.loads(text[text.find("{"): text.rfind("}") + 1])
    p = products[int(pick["index"])]
    return {
        "product_id": str(p.get("product_id") or p.get("id") or p.get("productId")),
        "sku_id": str(p.get("sku_id") or p.get("skuId") or "") or None,
        "name": p.get("name"),
        "pkg_qty": float(pick["pkg_qty"]),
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
    """items: [{"product_id", "sku_id", "quantity"}]. Requires an authenticated session."""
    return srv.call(T_CART_ADD_MANY, items=items)
