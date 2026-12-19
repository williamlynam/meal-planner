"""HEB shopping lists, through the same GraphQL API heb.com's own pages use.

The HEB MCP server has no list tools, so the planner sends these requests itself,
with your saved HEB session. Each is sent as full query text with its sha256
(automatic persisted queries), which HEB accepts and validates; unlike the cart's
bare ids, text doesn't go stale when HEB redeploys. If HEB renames a field, the
error names it.
"""
from __future__ import annotations

import hashlib

from .mcp_client import AuthRequired, ToolError

URL = "https://www.heb.com/graphql"
_ERR = "... on ShoppingListErrorV2 { code message title }"
QUERIES = {
    "getShoppingListsV2": (
        "query getShoppingListsV2 { getShoppingListsV2 { "
        "... on ShoppingListsWithHeaderPageV2 { lists { id name totalItemCount } } } }"),
    "createShoppingList": (
        "mutation createShoppingList($input: CreateShoppingListInputV2!) { createShoppingListV2(input: $input) { "
        "... on ShoppingListPreviewV2 { id name } " + _ERR + " } }"),
    "addToShoppingListV2Minimal": (
        "mutation addToShoppingListV2Minimal($input: AddShoppingListItemsInputV2!) { "
        "addShoppingListItemsV2(input: $input) { ... on ShoppingListV2 { id name itemPage { items { id } } } "
        + _ERR + " } }"),
    "deleteShoppingLists": (
        "mutation deleteShoppingLists($input: DeleteShoppingListsInputV2!) { deleteShoppingListsV2(input: $input) { "
        "... on ShoppingListsPreviewPageV2 { lists { id } } " + _ERR + " } }"),
}


def request(op: str, q: str, variables: dict, cookies=None) -> dict:
    """Send one query to HEB as full text; returns its "data"."""
    import httpx
    from texas_grocery_mcp.clients.graphql import HEBGraphQLClient

    body = {"operationName": op, "variables": variables, "query": q,
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": hashlib.sha256(q.encode()).hexdigest()}}}
    try:
        res = httpx.post(URL, json=body, cookies=cookies, timeout=30,
                         headers={**HEBGraphQLClient._BROWSER_HEADERS, "content-type": "application/json"})
        data = res.json()
    except (httpx.HTTPError, ValueError) as e:
        raise ToolError(f"{op} failed: {e}") from e
    if data.get("errors"):
        msg = data["errors"][0].get("message", "unknown error")
        if "auth" in msg.lower() or "login" in msg.lower():
            raise AuthRequired(f"HEB needs you signed in ({msg})")
        raise ToolError(f"{op} failed: {msg}")
    return data.get("data") or {}


def _call(op: str, variables: dict, field: str) -> dict:
    from . import heb, heb_session
    heb._renew()                                         # HEB's bot token, as for every HEB call
    if not heb_session.signed_in(heb_session.load()):
        raise AuthRequired("HEB lists need you signed in")
    from texas_grocery_mcp.auth.session import get_httpx_cookies

    out = request(op, QUERIES[op], variables, get_httpx_cookies()).get(field) or {}
    if "code" in out or "title" in out:                  # a ShoppingListErrorV2
        raise ToolError(f"{op} failed: {out.get('message') or out.get('code')}")
    return out


def lists() -> list[dict]:
    """Your HEB lists: [{id, name, totalItemCount}]."""
    return _call("getShoppingListsV2", {}, "getShoppingListsV2").get("lists", [])


def create(name: str, store_id: str) -> str:
    return _call("createShoppingList", {"input": {"name": name, "storeId": str(store_id)}},
                 "createShoppingListV2")["id"]


def delete(list_ids: list[str]) -> None:
    _call("deleteShoppingLists", {"input": {"ids": list_ids}}, "deleteShoppingListsV2")


def add(list_id: str, items: list[dict]) -> int:
    """items: [{"product_id"} or {"name"}, with "quantity"]. A name without a product
    goes on the list as text. Returns how many lines the list has after."""
    entries = []
    for it in items:
        what = {"productId": str(it["product_id"])} if it.get("product_id") else {"genericName": it["name"]}
        entries.append({"item": what, "quantityOrWeight": {"quantity": max(1, int(it.get("quantity") or 1))}})
    out = _call("addToShoppingListV2Minimal", {"input": {"listId": list_id, "listItems": entries}},
                "addShoppingListItemsV2")
    return len((out.get("itemPage") or {}).get("items") or [])


def make(name: str, items: list[dict], store_id: str) -> dict:
    """Make a list called `name` with these items, replacing a list you already have
    by that name (so sending a week again doesn't double it).
    Returns {"id", "name", "items", "replaced"}."""
    old = [l["id"] for l in lists() if l.get("name") == name]
    if old:
        delete(old)
    list_id = create(name, store_id)
    return {"id": list_id, "name": name, "items": add(list_id, items) if items else 0, "replaced": bool(old)}
