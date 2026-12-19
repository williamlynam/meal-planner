"""SQLite access. One file, no ORM."""
from __future__ import annotations

import json
import os
import sqlite3
from importlib import resources
from pathlib import Path

# Default to a fixed per-user location so it doesn't depend on the folder you run from.
DEFAULT_PATH = Path(os.environ.get("MEALAGENT_DB") or Path.home() / ".mealagent" / "mealagent.db")


def connect(path: Path | str = DEFAULT_PATH) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(resources.files("mealagent").joinpath("schema.sql").read_text())
    _add_columns(conn)
    return conn


# Columns added after the first release; CREATE TABLE IF NOT EXISTS can't add them
# to a database that already exists, so they're added here when missing.
NEW_COLUMNS = {
    "recipe": {
        "image": "TEXT",                 # photo URL for the recipe cards
        "author": "TEXT",
        "rating": "REAL",                # the site's average, e.g. 4.2
        "rating_count": "INTEGER",
        # 0 = in your library; 1 = you removed it here; 2 = no longer saved on NYT
        # (sync brings a 2 back if you save it again, never a 1).
        "removed": "INTEGER DEFAULT 0",
    },
    "plan": {
        "cost": "REAL",                  # what was added to the cart, when it was ordered
    },
}


def _add_columns(conn) -> None:
    for table, cols in NEW_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, kind in cols.items():
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    conn.commit()


def setting(conn, key: str):
    """A choice made on the Settings page, or None."""
    row = conn.execute("SELECT value FROM setting WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def set_setting(conn, key: str, value) -> None:
    conn.execute("INSERT INTO setting (key, value) VALUES (?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
    conn.commit()


def upsert_recipe(conn, r: dict, saved: bool = False) -> None:
    """Add or update a recipe. Fields the source didn't give (image, rating) keep
    what was stored; a recipe hidden because it was unsaved on NYT comes back."""
    conn.execute(
        """INSERT INTO recipe (id, title, url, servings, total_minutes, tags, saved,
                               image, author, rating, rating_count)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url,
             servings=excluded.servings, total_minutes=excluded.total_minutes,
             tags=excluded.tags, saved=MAX(recipe.saved, excluded.saved),
             image=COALESCE(excluded.image, recipe.image),
             author=COALESCE(excluded.author, recipe.author),
             rating=COALESCE(excluded.rating, recipe.rating),
             rating_count=COALESCE(excluded.rating_count, recipe.rating_count),
             removed=CASE WHEN recipe.removed = 2 THEN 0 ELSE recipe.removed END""",
        (str(r["id"]), r["title"], r.get("url"), r.get("servings"),
         r.get("total_minutes"), json.dumps(r.get("tags", [])), int(saved),
         r.get("image"), r.get("author"), r.get("rating"), r.get("rating_count")),
    )


def set_ingredients(conn, recipe_id: str, parsed: list[dict]) -> None:
    conn.execute("DELETE FROM recipe_ingredient WHERE recipe_id=?", (recipe_id,))
    conn.executemany(
        """INSERT INTO recipe_ingredient (recipe_id, line_no, raw, item, qty, unit, optional)
           VALUES (?,?,?,?,?,?,?)""",
        [(recipe_id, i, p["raw"], p.get("item"), p.get("qty"), p.get("unit"),
          int(p.get("optional", False))) for i, p in enumerate(parsed)],
    )
    for p in parsed:
        if p.get("item"):
            conn.execute(
                "INSERT OR IGNORE INTO ingredient (item, perishable, staple) VALUES (?,?,?)",
                (p["item"], int(p.get("perishable", True)), int(p.get("staple", False))),
            )
