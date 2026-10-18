"""What the commands and the local UI share: making plans, matching HEB
products, and filling the cart. Nothing here prints; callers decide how to show it.
"""
from __future__ import annotations

from typing import Callable

from . import catalog, learn, units
from .optimizer import LineItem, Plan, Weights, plan as run_plan, shopping_list


class NotFound(LookupError):
    pass


def make_plan(conn, k: int = 4, pool: int = 30, max_minutes: int | None = None,
              include: list[str] = (), exclude: list[str] = (),
              weights: Weights | None = None) -> tuple[int, Plan]:
    """Pick k recipes, save the plan as proposed, and return (plan id, plan).
    `include` recipes are always in it; `exclude` recipes never are."""
    prefs = learn.recipe_preferences(conn)
    every = catalog.load_recipes(conn)
    forced = [r for r in every if r.id in set(include)]
    fitting = {r.id for r in catalog.load_recipes(conn, max_minutes)}
    others = sorted((r for r in every if r.id in fitting and r not in forced
                     and r.id not in set(exclude)),
                    key=lambda r: prefs.get(r.id, 0), reverse=True)
    p = run_plan(forced + others[:pool], k, prefs, catalog.load_packages(conn),
                 catalog.load_pantry(conn), catalog.load_staples(conn), weights or Weights(),
                 [r.id for r in forced])
    cur = conn.execute("INSERT INTO plan (score) VALUES (?)", (p.score,))
    conn.executemany("INSERT INTO plan_recipe VALUES (?,?)",
                     [(cur.lastrowid, r.id) for r in p.recipes])
    conn.commit()
    return cur.lastrowid, p


def load_plan(conn, plan_id: int) -> Plan:
    """A saved plan, priced with today's products and pantry."""
    ids = [r[0] for r in conn.execute("SELECT recipe_id FROM plan_recipe WHERE plan_id=?", (plan_id,))]
    if not ids:
        raise NotFound(f"no plan #{plan_id}")
    recipes = [r for r in catalog.load_recipes(conn) if r.id in ids]
    return run_plan(recipes, len(recipes), {}, catalog.load_packages(conn),
                    catalog.load_pantry(conn), catalog.load_staples(conn))


def latest_plan_id(conn) -> int | None:
    row = conn.execute("SELECT MAX(id) FROM plan").fetchone()
    return row[0]


def lines_to_match(conn, plan_id: int | None = None) -> dict[str, LineItem]:
    """Ingredients without a saved product, one line per item, for one plan or
    (plan_id None) every recipe. For every recipe, each product is sized for one
    recipe's need, not all recipes' combined need, or the model would pick the
    biggest package."""
    if plan_id is None:
        packages, pantry, staples = (catalog.load_packages(conn), catalog.load_pantry(conn),
                                     catalog.load_staples(conn))
        lines = [l for r in catalog.load_recipes(conn)
                 for l in shopping_list([r], packages, pantry, staples)]
    else:
        lines = load_plan(conn, plan_id).lines
    known = {r["item"] for r in conn.execute("SELECT item FROM sku_pref")}
    # One pick per item: "1 onion" and "1/2 cup onion" are two lines but one product.
    missing: dict[str, LineItem] = {}
    for l in lines:
        if l.item not in known and l.packages:
            missing.setdefault(l.item, l)
    return missing


def match(conn, missing: dict[str, LineItem],
          on_item: Callable[[str, dict | None, str | None], None] = lambda *a: None) -> None:
    """Find and save an HEB product for each line. on_item(item, pick, error) is
    called after each one; pick is None when nothing fits. Raises AuthRequired
    when HEB needs you signed in, since every other item would fail the same way."""
    from .sources import heb
    lines_for = {r["item"]: r["raw"] for r in conn.execute(
        "SELECT item, raw FROM recipe_ingredient WHERE optional = 0 ORDER BY recipe_id, line_no")}
    with heb.server() as s:
        for l in missing.values():
            try:
                pick = heb.choose_product(s, l.item, f"{l.need:.0f} {l.base_unit}",
                                          lines_for.get(l.item, ""))
            except heb.AuthRequired:
                raise
            except Exception as e:                       # one bad item shouldn't stop the rest
                on_item(l.item, None, str(e))
                continue
            if pick:
                conn.execute(
                    """INSERT OR REPLACE INTO sku_pref (item, product_id, sku_id, name, pkg_qty,
                       pkg_unit, price, confidence) VALUES (?,?,?,?,?,?,?,0.5)""",
                    (l.item, pick["product_id"], pick["sku_id"], pick["name"], pick["pkg_qty"],
                     units.canon(pick["pkg_unit"]), pick["price"]))
                conn.commit()
            on_item(l.item, pick, None)


def cart_items(conn, p: Plan) -> tuple[list[tuple[LineItem, dict]], list[LineItem]]:
    """(lines with a product to add, lines still without one)."""
    prefs = {r["item"]: dict(r) for r in conn.execute("SELECT * FROM sku_pref")}
    adds, skipped = [], []
    for l in p.lines:
        if not l.packages:
            continue
        if l.item in prefs:
            adds.append((l, prefs[l.item]))
        else:
            skipped.append(l)
    return adds, skipped


def add_to_cart(conn, plan_id: int, p: Plan) -> dict:
    """Add the plan's products to your HEB cart. Only call this after you approved
    the list. Records what was added, moves its leftovers into the pantry and marks
    the plan carted. Returns {"added": [items], "failed": [{"item", "error"}]}.
    Raises ToolError, with HEB's reason, when nothing could be added."""
    from .sources import heb
    adds, _ = cart_items(conn, p)
    if not adds:
        return {"added": [], "failed": []}
    with heb.server() as s:
        res = heb.cart_add_many(s, [{"product_id": sp["product_id"], "sku_id": sp["sku_id"],
                                     "quantity": l.packages} for l, sp in adds])
    by_product = {str(sp["product_id"]): l.item for l, sp in adds}
    failed = [{"item": by_product.get(f["product_id"], f["product_id"]), "error": f["error"]}
              for f in res["failed"]]
    added = [(l, sp) for l, sp in adds if str(sp["product_id"]) in set(res["added"])]
    if not added:
        raise heb.ToolError(f"none of the items could be added: {failed[0]['error'] if failed else ''}")
    conn.executemany(
        "INSERT INTO cart_event (plan_id, item, product_id, qty, action) VALUES (?,?,?,?,'proposed')",
        [(plan_id, l.item, sp["product_id"], l.packages) for l, sp in added])
    in_cart = {l.item for l, _ in added}
    for l in p.lines:                                 # leftovers become pantry stock
        if l.leftover > 0 and l.item in in_cart:
            conn.execute(
                """INSERT INTO pantry (item, qty, unit, expires_on) VALUES (?,?,?,date('now','+7 days'))
                   ON CONFLICT(item) DO UPDATE SET qty=excluded.qty, unit=excluded.unit,
                   expires_on=excluded.expires_on, updated_at=CURRENT_TIMESTAMP""",
                (l.item, l.leftover, l.base_unit))
    conn.execute("UPDATE plan SET status='carted' WHERE id=?", (plan_id,))
    conn.commit()
    return {"added": [l.item for l, _ in added], "failed": failed}


def review_cart(conn, plan_id: int) -> list[tuple[str, str]]:
    """Compare your HEB cart with what was proposed and learn from it:
    returns [(item, 'kept' | 'removed')]."""
    from .sources import heb
    proposed = conn.execute(
        "SELECT item, product_id FROM cart_event WHERE plan_id=? AND action='proposed'",
        (plan_id,)).fetchall()
    with heb.server() as s:
        in_cart = {str(c.get("product_id") or c.get("id") or c.get("productId"))
                   for c in heb.cart_contents(s)}
    out = []
    for row in proposed:
        action = "kept" if row["product_id"] in in_cart else "removed"
        learn.record_cart_feedback(conn, plan_id, row["item"], row["product_id"], action)
        out.append((row["item"], action))
    return out


def amount(x: float, base: str) -> str:
    """A base-unit amount in kitchen units: 454 g -> "1 lb", 15 ml -> "1 tbsp"."""
    if base == "g":
        lb = x / units.MASS["lb"]
        return f"{lb:.3g} lb" if lb >= 1 else f"{x / units.MASS['oz']:.2g} oz"
    if base == "ml":
        for unit, limit in (("cup", 59), ("tbsp", 14), ("tsp", 0)):
            if x >= limit:
                return f"{x / units.VOLUME[unit]:.2g} {unit}"
    if base == "ea":
        return f"{round(x, 2):g}"
    return f"{round(x, 2):g} {base}"


# ---- Pantry and staples ----

def pantry(conn) -> dict:
    """What's on hand, what you always have, and ingredient names to suggest."""
    staples = {r["item"] for r in conn.execute("SELECT item FROM ingredient WHERE staple=1")}
    items = [{"item": r["item"], "qty": r["qty"], "unit": r["unit"],
              "amount": "enough" if r["qty"] is None else amount(r["qty"], r["unit"]),
              "expires_on": r["expires_on"], "staple": r["item"] in staples,
              "expired": bool(r["expired"])}
             for r in conn.execute(
                 """SELECT *, (expires_on IS NOT NULL AND expires_on < date('now')) AS expired
                    FROM pantry ORDER BY item""")]
    covers: dict[str, list[str]] = {}
    for r in conn.execute("SELECT pantry_item, covers FROM substitute ORDER BY covers"):
        covers.setdefault(r["pantry_item"], []).append(r["covers"])
    for i in items:
        i["covers"] = covers.get(i["item"], [])
    return {"items": items, "staples": sorted(staples), "known": _known(conn)}


def _known(conn) -> list[str]:
    return [r["item"] for r in conn.execute(
        "SELECT DISTINCT item FROM recipe_ingredient WHERE item IS NOT NULL ORDER BY item")]


def set_pantry(conn, item: str, qty: float | None = None, unit: str = "ea",
               expires_on: str | None = None, covers: list[str] | None = None) -> None:
    """Record what you have. qty None means "enough"; 0 means you're out (buy it,
    even if it's a staple). `covers` lists recipe ingredients this item stands in for
    (None leaves what it covers as it was)."""
    item = item.strip().lower()
    if covers is not None:
        conn.execute("DELETE FROM substitute WHERE pantry_item=?", (item,))
        conn.executemany("INSERT OR IGNORE INTO substitute (pantry_item, covers) VALUES (?,?)",
                         [(item, c.strip().lower()) for c in covers
                          if c.strip() and c.strip().lower() != item])
    amt, base = (None, units.canon(unit)) if qty is None else units.to_base(qty, unit)
    conn.execute("INSERT OR IGNORE INTO ingredient (item) VALUES (?)", (item,))
    conn.execute(
        """INSERT INTO pantry (item, qty, unit, expires_on) VALUES (?,?,?,?)
           ON CONFLICT(item) DO UPDATE SET qty=excluded.qty, unit=excluded.unit,
           expires_on=excluded.expires_on, updated_at=CURRENT_TIMESTAMP""",
        (item, amt, base, expires_on or None))
    conn.commit()


def remove_pantry(conn, item: str) -> None:
    conn.execute("DELETE FROM pantry WHERE item=?", (item,))
    conn.commit()


def set_staple(conn, item: str, staple: bool) -> None:
    """A staple is assumed on hand and left off the list (unless the pantry says 0)."""
    conn.execute("INSERT OR IGNORE INTO ingredient (item) VALUES (?)", (item,))
    conn.execute("UPDATE ingredient SET staple=? WHERE item=?", (int(staple), item))
    conn.commit()


# ---- Choosing a product yourself ----

def search_products(query: str, limit: int = 12) -> list[dict]:
    """HEB products for a search, with the package size read from each label."""
    from .sources import heb
    with heb.server() as s:
        found = heb.search(s, query, limit)
    out = []
    for p in found:
        size = heb._size_from(p)
        out.append({"product_id": str(p.get("product_id") or p.get("id") or p.get("productId")),
                    "sku_id": str(p.get("sku") or p.get("sku_id") or p.get("skuId") or "") or None,
                    "name": p.get("name"), "price": heb._price(p),
                    "pkg_qty": size[0] if size else 1.0, "pkg_unit": size[1] if size else "ea"})
    return out


def pin_product(conn, item: str, product: dict) -> None:
    """Use this HEB product for the ingredient from now on (as `mealagent prefer` does)."""
    current = conn.execute("SELECT product_id FROM sku_pref WHERE item=?", (item,)).fetchone()
    conn.execute("INSERT OR IGNORE INTO ingredient (item) VALUES (?)", (item,))
    learn.record_cart_feedback(conn, None, item, current[0] if current else "", "swapped", {
        "product_id": product["product_id"], "sku_id": product.get("sku_id"),
        "name": product.get("name"), "price": product.get("price"),
        "pkg_qty": product.get("pkg_qty") or 1.0,
        "pkg_unit": units.canon(product.get("pkg_unit") or "ea")})


# ---- Substitutes ----

_FLAVORS = {"chicken": "chicken", "beef": "beef", "vegetable": "vegetable", "veggie": "vegetable",
            "mushroom": "mushroom", "turkey": "turkey", "bone": "chicken"}
_CONCENTRATES = ("bouillon", "base", "concentrate", "stock cube", "stock pot")
_ALSO = {"lemon": ["lemon juice", "lemon zest"], "lime": ["lime juice", "lime zest"],
         "orange": ["orange juice", "orange zest"], "butter": ["unsalted butter"],
         "unsalted butter": ["butter"], "salted butter": ["butter"],
         "greek yogurt": ["yogurt", "plain yogurt"], "fresh ginger": ["ginger"],
         "garlic": ["garlic clove"], "scallion": ["green onion"], "green onion": ["scallion"]}


def suggest_covers(conn, item: str) -> list[str]:
    """Recipe ingredients a pantry item could stand in for: a bouillon or base covers
    that flavor's broth and stock, broth and stock cover each other, a lemon covers
    lemon juice and zest. Names your recipes use come first, including longer ones
    ("low-sodium chicken broth")."""
    n = item.strip().lower()
    targets: list[str] = []
    flavors = [f for word, f in _FLAVORS.items() if word in n] or ["chicken", "beef", "vegetable"]
    if any(c in n for c in _CONCENTRATES):
        targets = [f"{f} {kind}" for f in dict.fromkeys(flavors) for kind in ("broth", "stock")]
    elif n.endswith(" broth") or n.endswith(" stock"):
        base = n.rsplit(" ", 1)[0]
        targets = [f"{base} broth", f"{base} stock"]
    targets += _ALSO.get(n, [])
    known = _known(conn)
    found = [k for k in known if any(t in k for t in targets)]   # "low-sodium chicken broth"
    return [t for t in dict.fromkeys(found + targets) if t != n]
