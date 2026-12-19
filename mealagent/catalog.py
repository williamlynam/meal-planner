"""Load optimizer inputs (recipes, packages, pantry, staples) from SQLite."""
from __future__ import annotations

import json

from .optimizer import Ingredient, Package, Recipe


def load_recipes(conn, max_minutes: int | None = None, saved_only: bool = False,
                 include_removed: bool = False) -> list[Recipe]:
    """Recipes to plan with. Removed ones are left out, except when reloading a past
    plan that used them (include_removed)."""
    q = "SELECT * FROM recipe WHERE 1=1" if include_removed else "SELECT * FROM recipe WHERE removed = 0"
    args: list = []
    if max_minutes:
        q += " AND (total_minutes IS NULL OR total_minutes <= ?)"
        args.append(max_minutes)
    if saved_only:
        q += " AND saved = 1"
    out = []
    for r in conn.execute(q, args):
        ings = [Ingredient(i["item"], i["qty"], i["unit"] or "ea", bool(i["optional"]))
                for i in conn.execute(
                    "SELECT * FROM recipe_ingredient WHERE recipe_id=? ORDER BY line_no", (r["id"],))]
        if ings:
            out.append(Recipe(r["id"], r["title"], ings, json.loads(r["tags"] or "[]"),
                              r["total_minutes"]))
    return out


def load_packages(conn) -> dict[str, Package]:
    load_densities(conn)                                 # so cups can be counted against weights
    rows = conn.execute(
        """SELECT s.*, COALESCE(i.perishable, 1) AS perishable
           FROM sku_pref s LEFT JOIN ingredient i USING(item)""")
    return {r["item"]: Package(r["pkg_qty"], r["pkg_unit"], r["price"], bool(r["perishable"]))
            for r in rows if r["pkg_qty"] is not None}


def load_densities(conn) -> None:
    """The model's rough densities for ingredients nothing else covers (units.density)."""
    from . import units
    units.LEARNED.update({r["item"]: r["g_per_ml"] for r in conn.execute("SELECT * FROM density")})


def load_pantry(conn) -> dict[str, tuple[float | None, str]]:
    """What's on hand: {item: (amount in base units, or None for "enough", base unit)}.
    An ingredient a stocked pantry item covers (see covered_by) counts as enough."""
    have = {r["item"]: (r["qty"], r["unit"]) for r in conn.execute(
        "SELECT * FROM pantry WHERE expires_on IS NULL OR expires_on >= date('now')")}
    for covers in covered_by(conn):
        have[covers] = (None, "ea")
    return have


def covered_by(conn) -> dict[str, str]:
    """{ingredient: pantry item covering it} for pantry items that are in stock:
    not expired and not marked 0 (out)."""
    return {r["covers"]: r["pantry_item"] for r in conn.execute(
        """SELECT s.covers, s.pantry_item FROM substitute s JOIN pantry p ON p.item = s.pantry_item
           WHERE (p.expires_on IS NULL OR p.expires_on >= date('now'))
             AND (p.qty IS NULL OR p.qty > 0)
           ORDER BY s.pantry_item""")}


def load_staples(conn) -> set[str]:
    """Staples to leave off the list: all of them except any the pantry says you're out of."""
    staples = {r["item"] for r in conn.execute("SELECT item FROM ingredient WHERE staple=1")}
    out_of = {r["item"] for r in conn.execute(
        "SELECT item FROM pantry WHERE qty IS NOT NULL AND qty <= 0")}   # qty 0 = "I'm out, buy it"
    return staples - out_of
