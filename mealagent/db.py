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
    return conn


def upsert_recipe(conn, r: dict, saved: bool = False) -> None:
    conn.execute(
        """INSERT INTO recipe (id, title, url, servings, total_minutes, tags, saved)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url,
             servings=excluded.servings, total_minutes=excluded.total_minutes,
             tags=excluded.tags, saved=MAX(recipe.saved, excluded.saved)""",
        (str(r["id"]), r["title"], r.get("url"), r.get("servings"),
         r.get("total_minutes"), json.dumps(r.get("tags", [])), int(saved)),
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
