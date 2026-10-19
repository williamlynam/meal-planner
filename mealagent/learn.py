"""Turn your history into numbers the optimizer can use.

No model training: transparent signals you can inspect in SQLite.

- Recipe preference: your rating for that recipe, plus your average rating for
  its tags (so an unrated Thai recipe benefits from Thai dishes you liked), plus a
  bonus for recipes in your saved box, minus a recency penalty so the same dish
  doesn't show up every week. A recipe counts as cooked in the week you ordered a
  plan with it.
- SKU preference: keeping the agent's product raises confidence; swapping
  replaces it with your choice; removing an item repeatedly marks the ingredient
  as a pantry staple.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone

SAVED_BONUS = 0.5
TAG_WEIGHT = 0.3
RECENT_DAYS = 21
RECENT_PENALTY = 1.0
STAPLE_AFTER_REMOVALS = 2


def _centered(rating: float) -> float:
    return (rating - 3.0) / 2.0          # 1..5 -> -1..+1


def last_cooked(conn) -> dict[str, datetime]:
    """{recipe: when you last ordered a plan with it}: that's when you cooked it."""
    return {r[0]: datetime.fromisoformat(r[1]).replace(tzinfo=timezone.utc) for r in conn.execute(
        """SELECT pr.recipe_id, MAX(p.created_at) FROM plan_recipe pr JOIN plan p ON p.id = pr.plan_id
           WHERE p.status IN ('carted', 'listed', 'done') GROUP BY pr.recipe_id""")}


def rate(conn, recipe_id: str, stars: int, again: bool | None = None) -> None:
    """Your rating for a recipe, replacing any earlier one."""
    conn.execute("""INSERT INTO rating (recipe_id, stars, again) VALUES (?,?,?)
                    ON CONFLICT(recipe_id) DO UPDATE SET stars=excluded.stars, again=excluded.again,
                    rated_at=CURRENT_TIMESTAMP""",
                 (recipe_id, stars, None if again is None else int(again)))
    conn.commit()


def recipe_preferences(conn) -> dict[str, float]:
    recipes = {r["id"]: r for r in conn.execute("SELECT id, tags, saved FROM recipe")}
    per_recipe: dict[str, list[float]] = defaultdict(list)
    per_tag: dict[str, list[float]] = defaultdict(list)
    for r in conn.execute("SELECT recipe_id, stars, again FROM rating"):
        v = _centered(r["stars"]) + (0.5 if r["again"] else 0)
        per_recipe[r["recipe_id"]].append(v)
        rec = recipes.get(r["recipe_id"])
        for t in json.loads(rec["tags"] or "[]") if rec else []:
            per_tag[t].append(v)
    cooked = last_cooked(conn)

    tag_avg = {t: sum(v) / len(v) for t, v in per_tag.items()}
    now = datetime.now(timezone.utc)
    prefs = {}
    for rid, rec in recipes.items():
        score = SAVED_BONUS if rec["saved"] else 0.0
        if per_recipe[rid]:
            score += sum(per_recipe[rid]) / len(per_recipe[rid])
        tags = [t for t in json.loads(rec["tags"] or "[]") if t in tag_avg]
        if tags:
            score += TAG_WEIGHT * sum(tag_avg[t] for t in tags) / len(tags)
        if rid in cooked and (now - cooked[rid]).days < RECENT_DAYS:
            score -= RECENT_PENALTY
        prefs[rid] = score
    return prefs


def record_cart_feedback(conn, plan_id: int, item: str, proposed_product: str,
                         action: str, swapped_to: dict | None = None) -> None:
    """action: kept | removed | swapped. swapped_to is the HEB product you picked."""
    conn.execute(
        "INSERT INTO cart_event (plan_id, item, product_id, action, swapped_to) VALUES (?,?,?,?,?)",
        (plan_id or None, item, proposed_product or None, action, (swapped_to or {}).get("product_id")))
    if action == "kept":
        conn.execute("UPDATE sku_pref SET confidence = MIN(1.0, confidence + 0.15) WHERE item=?",
                     (item,))
    elif action == "swapped" and swapped_to:
        conn.execute(
            """INSERT INTO sku_pref (item, product_id, sku_id, name, pkg_qty, pkg_unit, price, confidence)
               VALUES (:item,:product_id,:sku_id,:name,:pkg_qty,:pkg_unit,:price,0.8)
               ON CONFLICT(item) DO UPDATE SET product_id=excluded.product_id,
                 sku_id=excluded.sku_id, name=excluded.name, pkg_qty=excluded.pkg_qty,
                 pkg_unit=excluded.pkg_unit, price=excluded.price, confidence=0.8,
                 updated_at=CURRENT_TIMESTAMP""",
            {"item": item, "sku_id": None, "name": None, "pkg_qty": None, "pkg_unit": None,
             "price": None, **swapped_to})
    elif action == "removed":
        n = conn.execute("SELECT COUNT(*) FROM cart_event WHERE item=? AND action='removed'",
                         (item,)).fetchone()[0]
        if n >= STAPLE_AFTER_REMOVALS:
            conn.execute("UPDATE ingredient SET staple=1 WHERE item=?", (item,))
    conn.commit()
