"""Finding H-E-B stores, with the same search heb.com's own "Select a store" uses.

Sent as full query text, like the lists (heb_lists.py): the HEB server's store search
goes by a query id HEB has retired. HEB looks up the address itself, and none of this
needs a sign-in.
"""
from __future__ import annotations

import re

from .heb_lists import request

QUERY = (
    "query StorePickerSearch($address: String!, $radius: Int!) { "
    "searchStoresByAddress(address: $address, radiusMiles: $radius, fulfillmentChannels: [], "
    'includeEcommInactive: false, retailFormatCodes: ["P", "NP"]) { stores { distanceMiles '
    "store { storeNumber name address { streetAddress locality region postalCode } "
    "latitude longitude storeFulfillments { name } } } } }")


def _title(text: str | None) -> str:
    """HEB stores addresses in capitals: "1601 NOGALITOS" -> "1601 Nogalitos"."""
    return " ".join(w if w[:1].isdigit() else w.capitalize() for w in (text or "").split())


def _url(number: str, name: str, city: str, state: str) -> str:
    def slug(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return f"https://www.heb.com/heb-store/{slug(state)}/{slug(city)}/{slug(name)}-{number}"


def search(near: str, radius_miles: int = 100) -> list[dict]:
    """The stores nearest an address, city or zip, closest first (HEB gives up to 25):
    [{id, name, street, city, zip, miles, lat, lng, curbside, delivery, url}]."""
    data = request("StorePickerSearch", QUERY, {"address": near, "radius": radius_miles})
    out = []
    for r in (data.get("searchStoresByAddress") or {}).get("stores") or []:
        s = r.get("store") or {}
        if not s.get("storeNumber"):
            continue
        a = s.get("address") or {}
        ways = {f.get("name") for f in s.get("storeFulfillments") or []}
        number, city, state = str(s["storeNumber"]), a.get("locality") or "", a.get("region") or "TX"
        out.append({
            "id": number, "name": s.get("name") or f"Store {number}",
            "street": _title(a.get("streetAddress")), "city": f"{_title(city)}, {state}",
            "zip": (a.get("postalCode") or "")[:5], "miles": r.get("distanceMiles"),
            "lat": s.get("latitude"), "lng": s.get("longitude"),
            "curbside": "CURBSIDE_PICKUP" in ways, "delivery": "CURBSIDE_DELIVERY" in ways,
            "url": _url(number, s.get("name") or "store", city, state)})
    return sorted(out, key=lambda s: s["miles"] if s["miles"] is not None else 1e9)
