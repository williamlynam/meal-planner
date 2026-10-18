"""Turn your history into numbers the optimizer can use.

No model training: transparent signals you can inspect in SQLite.

- Recipe preference: your ratings for that recipe, plus your average rating for
  its tags (so an unrated Thai recipe benefits from Thai dishes you liked), plus a
  bonus for recipes in your saved box, minus a recency penalty so the same dish
  doesn't show up every week.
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


def recipe_preferences(conn) -> dict[str, float]:
    recipes = {r["id"]: r for r in conn.execute("SELECT id, tags, saved FROM recipe")}
    logs = conn.execute(
        "SELECT recipe_id, rating, again, cooked, logged_at FROM cook_log").fetchall()

    per_recipe: dict[str, list[float]] = defaultdict(list)
    per_tag: dict[str, list[float]] = defaultdict(list)
    last_cooked: dict[str, datetime] = {}
    for l in logs:
        if l["rating"] is not None:
            v = _centered(l["rating"]) + (0.5 if l["again"] else 0)
            per_recipe[l["recipe_id"]].append(v)
            rec = recipes.get(l["recipe_id"])
            for t in json.loads(rec["tags"] or "[]") if rec else []:
                per_tag[t].append(v)
        if l["cooked"]:
            ts = datetime.fromisoformat(l["logged_at"]).replace(tzinfo=timezone.utc)
            last_cooked[l["recipe_id"]] = max(ts, last_cooked.get(l["recipe_id"], ts))
        elif l["cooked"] == 0:
            per_recipe[l["recipe_id"]].append(-0.25)   # planned but skipped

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
        if rid in last_cooked and (now - last_cooked[rid]).days < RECENT_DAYS:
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


def log_cooked(conn, recipe_id: str, plan_id: int | None, cooked: bool,
               rating: int | None = None, again: bool | None = None) -> None:
    conn.execute(
        "INSERT INTO cook_log (recipe_id, plan_id, cooked, rating, again) VALUES (?,?,?,?,?)",
        (recipe_id, plan_id, int(cooked), rating, None if again is None else int(again)))
    conn.commit()
