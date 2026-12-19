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
    """Pick k recipes and return (plan id, plan). The plan is a draft, replacing any
    earlier draft, until you add it to your cart (add_to_cart saves it).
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
    discard_drafts(conn)
    cur = conn.execute("INSERT INTO plan (score, status) VALUES (?, 'draft')", (p.score,))
    conn.executemany("INSERT INTO plan_recipe VALUES (?,?)",
                     [(cur.lastrowid, r.id) for r in p.recipes])
    conn.commit()
    return cur.lastrowid, p


def load_plan(conn, plan_id: int) -> Plan:
    """A saved plan, priced with today's products and pantry."""
    ids = [r[0] for r in conn.execute("SELECT recipe_id FROM plan_recipe WHERE plan_id=?", (plan_id,))]
    if not ids:
        raise NotFound(f"no plan #{plan_id}")
    recipes = [r for r in catalog.load_recipes(conn, include_removed=True) if r.id in ids]
    packages = catalog.load_packages(conn)
    p = run_plan(recipes, len(recipes), {}, packages,
                 catalog.load_pantry(conn), catalog.load_staples(conn))
    _apply_buy_counts(conn, plan_id, p, packages)
    return p


def _apply_buy_counts(conn, plan_id: int, p: Plan, packages: dict) -> None:
    """Use your package counts for this plan (set_buy) in place of the planner's.
    An item on two lines ("1 onion", "1/2 cup onion") gets the count once."""
    counts = dict(conn.execute("SELECT item, packages FROM plan_override WHERE plan_id=?", (plan_id,)))
    seen: set[str] = set()
    for l in p.lines:
        if l.item not in counts:
            continue
        first = l.item not in seen
        seen.add(l.item)
        n = counts[l.item] if first else 0
        pkg = packages.get(l.item)
        l.packages, l.note = n, "your count" if first else "counted on the other line"
        l.cost = n * pkg.price if pkg and pkg.price is not None else None
        l.leftover = l.waste_frac = 0.0
        if pkg:
            pkg_amt, pkg_base = units.to_base(pkg.qty, pkg.unit)
            if pkg_base == l.base_unit and pkg_amt > 0:
                l.leftover = max(0.0, n * pkg_amt - (l.need - l.on_hand))
                l.waste_frac = l.leftover / pkg_amt if pkg.perishable else 0.0


def set_buy(conn, plan_id: int, item: str, packages: int | None) -> None:
    """Buy this many packages of an item for this plan; None goes back to the planner's count."""
    if packages is None:
        conn.execute("DELETE FROM plan_override WHERE plan_id=? AND item=?", (plan_id, item))
    else:
        conn.execute("INSERT OR REPLACE INTO plan_override (plan_id, item, packages) VALUES (?,?,?)",
                     (plan_id, item, packages))
    conn.commit()


def set_package_size(conn, item: str, qty: float, unit: str) -> None:
    """Say how much one package of the item's HEB product holds, in the recipe's
    units if you like ("Fresh Garlic" holds about 10 cloves), so the planner can
    count packages instead of assuming one. Kept for future plans."""
    conn.execute("""UPDATE sku_pref SET pkg_qty=?, pkg_unit=?, confidence=MAX(confidence, 0.8),
                    updated_at=CURRENT_TIMESTAMP WHERE item=?""", (qty, units.canon(unit), item))
    conn.commit()


DRAFT = ("draft", "proposed")                 # 'proposed' is what drafts were called before
ORDERED = ("carted", "listed", "done")


def discard_drafts(conn) -> None:
    """Drop unordered plans: only plans you added to your cart are kept."""
    drafts = [r[0] for r in conn.execute(
        f"SELECT id FROM plan WHERE status IN {DRAFT}")]
    if drafts:
        marks = ",".join("?" * len(drafts))
        conn.execute(f"UPDATE cook_log SET plan_id = NULL WHERE plan_id IN ({marks})", drafts)
        conn.execute(f"DELETE FROM plan WHERE id IN ({marks})", drafts)   # recipes, counts cascade
        conn.commit()


def latest_plan_id(conn) -> int | None:
    """The plan to show: your draft, else the plan you ordered last."""
    row = conn.execute(f"SELECT MAX(id) FROM plan WHERE status IN {DRAFT}").fetchone()
    if row[0]:
        return row[0]
    row = conn.execute(f"SELECT id FROM plan WHERE status IN {ORDERED} "
                       "ORDER BY created_at DESC, id DESC LIMIT 1").fetchone()
    return row[0] if row else None


def clear_history(conn, ratings: bool = False) -> int:
    """Forget the plans you ordered: their recipes, counts and cart records, and so
    when you cooked things. Your current draft stays. With `ratings`, your ratings
    go too. Returns how many plans were removed."""
    ordered = [r[0] for r in conn.execute(f"SELECT id FROM plan WHERE status IN {ORDERED}")]
    conn.execute("DELETE FROM cart_event")
    conn.execute("DELETE FROM cook_log")
    if ordered:
        conn.execute(f"DELETE FROM plan WHERE id IN ({','.join('?' * len(ordered))})", ordered)
    if ratings:
        conn.execute("DELETE FROM rating")
    conn.commit()
    return len(ordered)


def history(conn) -> list[dict]:
    """Plans you ordered, newest first: {id, ordered_at, cost, recipes: [{id, title, image}]}."""
    out = []
    for p in conn.execute(f"SELECT id, created_at, cost FROM plan WHERE status IN {ORDERED} "
                          "ORDER BY created_at DESC, id DESC"):
        recipes = [dict(r) for r in conn.execute(
            """SELECT r.id, r.title, r.image FROM plan_recipe pr JOIN recipe r ON r.id = pr.recipe_id
               WHERE pr.plan_id = ? ORDER BY r.title""", (p["id"],))]
        out.append({"id": p["id"], "ordered_at": p["created_at"], "cost": p["cost"], "recipes": recipes})
    return out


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
    fill_densities(conn)


def fill_densities(conn, use_llm: bool = True) -> list[str]:
    """Ask the model, once each, for rough densities the planner still lacks where a
    recipe measures by volume and its product is sold by weight (or the reverse),
    so those lines count packages instead of buying one. Returns the items learned."""
    from . import normalize
    packages, pantry, staples = (catalog.load_packages(conn), catalog.load_pantry(conn),
                                 catalog.load_staples(conn))
    stuck = sorted({l.item for r in catalog.load_recipes(conn)
                    for l in shopping_list([r], packages, pantry, staples)
                    if l.note.startswith(("recipe uses ml, package sold in g",
                                          "recipe uses g, package sold in ml"))
                    and units.density(l.item) is None})
    learned = []
    for item in stuck if use_llm else []:
        d = normalize.guess_density(item)
        if d:
            conn.execute("INSERT OR REPLACE INTO density (item, g_per_ml) VALUES (?, ?)", (item, d))
            conn.commit()
            learned.append(item)
    catalog.load_densities(conn)
    return learned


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
    _save_ordered(conn, plan_id, p, [l for l, _ in added], "carted")
    return {"added": [l.item for l, _ in added], "failed": failed}


def _save_ordered(conn, plan_id: int, p: Plan, bought: list[LineItem], status: str) -> None:
    """The plan is ordered (status 'carted' or 'listed'): save it to your history,
    dated today, since this is the week you cook these recipes, and move what's
    left over into the pantry."""
    items = {l.item for l in bought}
    for l in p.lines:
        if l.leftover > 0 and l.item in items:
            conn.execute(
                """INSERT INTO pantry (item, qty, unit, expires_on) VALUES (?,?,?,date('now','+7 days'))
                   ON CONFLICT(item) DO UPDATE SET qty=excluded.qty, unit=excluded.unit,
                   expires_on=excluded.expires_on, updated_at=CURRENT_TIMESTAMP""",
                (l.item, l.leftover, l.base_unit))
    conn.execute("UPDATE plan SET status=?, created_at=CURRENT_TIMESTAMP, cost=? WHERE id=?",
                 (status, round(sum(l.cost or 0 for l in bought), 2), plan_id))
    conn.commit()


def week_name(day=None) -> str:
    """'Week of Oct 19': what a plan's HEB list is called."""
    from datetime import date
    day = day or date.today()
    return f"Week of {day:%b} {day.day}"


def list_items(conn, p: Plan) -> list[dict]:
    """What goes on the plan's HEB list: [{item, product_id, product, quantity}]. An
    ingredient without an HEB product goes on as its name, so nothing is dropped."""
    adds, missing = cart_items(conn, p)
    out = [{"item": l.item, "product_id": sp["product_id"], "product": sp["name"],
            "quantity": l.packages, "price": sp["price"]} for l, sp in adds]
    out += [{"item": l.item, "product_id": None, "product": None, "quantity": l.packages,
             "price": None} for l in missing]
    return sorted(out, key=lambda i: i["item"])


def add_to_list(conn, plan_id: int, p: Plan) -> dict:
    """Put the plan on an HEB list named for this week (replacing a list you already
    have with that name) and save the plan to your history.
    Returns {"id", "name", "items", "replaced"}."""
    from .sources import heb, heb_lists
    items, store = list_items(conn, p), heb.store_id()
    if not store:
        raise heb.ToolError("choose your H-E-B store in Settings first")
    made = heb_lists.make(week_name(), [{"product_id": i["product_id"], "name": i["item"],
                                         "quantity": i["quantity"]} for i in items], store)
    _save_ordered(conn, plan_id, p, [l for l in p.lines if l.packages], "listed")
    return made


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
    n = round(x, 2)
    if n != 1 and base in units.COUNT:                   # "10 cloves", "2 bunches"
        base += "es" if base.endswith(("ch", "sh")) else "s"
    return f"{n:g} {base}"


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
        pid = str(p.get("product_id") or p.get("id") or p.get("productId"))
        out.append({"product_id": pid,
                    "sku_id": str(p.get("sku") or p.get("sku_id") or p.get("skuId") or "") or None,
                    "name": p.get("name"), "price": heb._price(p),
                    "pkg_qty": size[0] if size else 1.0, "pkg_unit": size[1] if size else "ea",
                    "url": heb.product_url(pid, p.get("name")), "image": p.get("image_url"),
                    "aisle": p.get("aisle")})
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


# ---- Adding recipes ----

def _save_recipe(conn, r: dict, use_llm: bool = True,
                 on_note: Callable[[str], None] = lambda text: None) -> int:
    from . import db, normalize
    db.upsert_recipe(conn, r, saved=True)
    parsed = normalize.parse_lines(
        conn, r["ingredient_lines"], use_llm=use_llm, on_error=lambda why: on_note(
            f"Read {r['title']}'s ingredients without the model, so check them. {why}"))
    db.set_ingredients(conn, r["id"], parsed)
    conn.commit()
    return len(parsed)


def sync_nyt(conn, pages: int = 50, refresh: bool = False, use_llm: bool = True,
             on_start: Callable[[int, int], None] = lambda saved, todo: None,
             on_recipe: Callable[[str, int], None] = lambda title, n: None,
             on_note: Callable[[str], None] = lambda text: None) -> None:
    """Pull your NYT Cooking saved recipes and parse their ingredients. Each recipe is
    saved as it finishes, and recipes already fully parsed are skipped unless
    `refresh`. Recipes you've unsaved on NYT are hidden (they come back if you save
    them again), and recipes without a photo, author or rating get them.
    on_start(saved, to do) once, on_recipe(title, ingredients) per recipe, on_note(text)
    for the other steps."""
    from .sources import nyt
    done = {r[0] for r in conn.execute(
        """SELECT recipe_id FROM recipe_ingredient GROUP BY recipe_id
           HAVING SUM(raw NOT IN (SELECT raw FROM parse_cache)) = 0""")}
    with nyt.server() as s:
        saved, complete = nyt.list_all_saved(s, pages)
        ids = {str(i.get("id") or i.get("recipe_id")) for i in saved}
        todo = [i for i in saved if refresh or str(i.get("id") or i.get("recipe_id")) not in done]
        on_start(len(saved), len(todo))
        for item in todo:
            r = nyt.get(s, str(item.get("id") or item.get("recipe_id")))
            r["image"] = r.get("image") or _photo(r.get("url"))
            on_recipe(r["title"], _save_recipe(conn, r, use_llm, on_note))
        # Saved on NYT again after being unsaved: back in the library (parsed already).
        conn.executemany("UPDATE recipe SET removed = 0 WHERE removed = 2 AND id = ?",
                         [(i,) for i in ids])
        if complete:                                     # only a full list proves "unsaved"
            rows = conn.execute("SELECT id, title FROM recipe WHERE id NOT LIKE 'web-%' AND removed = 0").fetchall()
            gone = [r for r in rows if r["id"] not in ids]
            conn.executemany("UPDATE recipe SET removed = 2 WHERE id = ?", [(r["id"],) for r in gone])
            conn.commit()
            if gone:
                on_note(f"Hid {len(gone)} you've unsaved on NYT: " + ", ".join(r["title"] for r in gone))
        # Photos, authors and ratings for recipes synced before those were kept.
        missing = conn.execute(
            """SELECT id, title, url, image, rating FROM recipe
               WHERE removed = 0 AND url IS NOT NULL AND (image IS NULL OR
                     (rating IS NULL AND id NOT LIKE 'web-%'))""").fetchall()
        if missing:
            on_note(f"Getting photos for {len(missing)} recipes…")
        for r in missing:
            image = r["image"]
            if not r["id"].startswith("web-"):
                d = nyt.get(s, r["id"])
                image = image or d.get("image")
                conn.execute("""UPDATE recipe SET author = COALESCE(author, ?), rating = ?,
                                rating_count = ?, image = ? WHERE id = ?""",
                             (d.get("author"), d.get("rating"), d.get("rating_count"), image, r["id"]))
            if image is None:
                conn.execute("UPDATE recipe SET image = ? WHERE id = ?",
                             (_photo(r["url"], browser=r["id"].startswith("web-")), r["id"]))
            conn.commit()


def _photo(url: str | None, browser: bool = False) -> str | None:
    from .sources import web_recipe
    return web_recipe.page_image(url, use_browser=browser) if url else None


def import_text(conn, title: str, ingredient_lines: list[str], total_minutes: int | None = None,
                servings: float | None = None,
                on_note: Callable[[str], None] = lambda text: None) -> dict:
    """Add a recipe you pasted (after checking what was read from it):
    {"id", "title", "ingredients"}. Raises web_recipe.NotARecipe without ingredients."""
    from .sources import web_recipe
    r = web_recipe.text_recipe(title, ingredient_lines, total_minutes, servings)
    return {"id": r["id"], "title": r["title"], "ingredients": _save_recipe(conn, r, on_note=on_note)}


def remove_recipe(conn, recipe_id: str, removed: bool = True) -> None:
    """Take a recipe out of your library, or put it back. It's hidden, not deleted,
    so past plans and ratings keep it; NYT sync doesn't bring back one you removed."""
    conn.execute("UPDATE recipe SET removed = ? WHERE id = ?", (1 if removed else 0, recipe_id))
    conn.commit()


def import_recipe(conn, url: str, on_note: Callable[[str], None] = lambda text: None) -> dict:
    """Add the recipe at a link to your library: {"id", "title", "ingredients"}.
    NYT Cooking links use your NYT subscription; other sites are read from the
    recipe data they embed (sources/web_recipe.py). Raises web_recipe.NotARecipe."""
    from .sources import nyt, web_recipe
    m = web_recipe.NYT_LINK.search(url)
    if m:
        with nyt.server() as s:
            r = nyt.get(s, m.group(1))
        r["image"] = r.get("image") or _photo(r.get("url") or url)
    else:
        r = web_recipe.fetch(url)
    return {"id": r["id"], "title": r["title"], "ingredients": _save_recipe(conn, r, on_note=on_note)}
