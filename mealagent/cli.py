"""Command line: sync -> plan -> match -> cart -> review -> log.

  mealagent demo                 try the planner on sample data, no accounts needed
  mealagent doctor               check your setup: keys, servers, tool names, logins
  mealagent stores ZIP           find your HEB store id
  mealagent login nyt|heb        sign in once (NYT cookie, or a browser window for HEB)
  mealagent tools                list the tools both MCP servers expose (verify names)
  mealagent sync                 pull your NYT saved recipes, parse ingredients
  mealagent plan -k 4            pick recipes, print shopping list, save as proposed
  mealagent match PLAN           find HEB products for ingredients that don't have one
  mealagent cart PLAN            show the cart diff, add to HEB cart after you approve
  mealagent review PLAN          after you edit the cart on heb.com, learn from it
  mealagent cooked RECIPE -r 4   log a meal and rating
  mealagent prefer ITEM ID       pin an HEB product for an ingredient
  mealagent pantry ITEM QTY UNIT record what's on hand (QTY 0 = out, buy it)
"""
from __future__ import annotations

import json
from typing import Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

load_dotenv()      # before our imports: db, llm and the sources read settings at import

from . import catalog, db, learn, normalize, units  # noqa: E402
from .optimizer import Weights, plan as run_plan, shopping_list  # noqa: E402

app = typer.Typer(add_completion=False, help=__doc__)
login_app = typer.Typer(add_completion=False, help="Sign in to NYT Cooking or HEB.")
app.add_typer(login_app, name="login")
con = Console()


def _amt(x: float, unit: str) -> str:
    if unit in ("g", "ml"):
        return f"{x:.0f} {unit}"
    return f"{round(x, 2):g} {unit}"


def _show_plan(p, title="Plan") -> None:
    con.print(f"\n[bold]{title}[/]  score {p.score:.2f}   est. ${p.cost:.2f}   "
              f"waste {p.waste:.2f} pkgs")
    for r in p.recipes:
        mins = f"{r.minutes} min" if r.minutes else ""
        con.print(f"  • {r.title}  [dim]{mins} {', '.join(r.tags[:3])}[/]")
    t = Table(show_edge=False, pad_edge=False)
    for c in ("item", "need", "on hand", "buy", "leftover", "$", "used by", "note"):
        t.add_column(c)
    for l in p.lines:
        shared = len(l.used_by) > 1
        t.add_row(f"[green]{l.item}[/]" if shared else l.item,
                  _amt(l.need, l.base_unit), _amt(l.on_hand, l.base_unit) if l.on_hand else "",
                  str(l.packages) if l.packages else "—",
                  _amt(l.leftover, l.base_unit) if l.leftover > 1e-6 else "",
                  f"{l.cost:.2f}" if l.cost else "", ", ".join(l.used_by), l.note)
    con.print(t)
    con.print("[dim]green = shared across recipes[/]")


@app.command()
def demo(k: int = typer.Option(3, "-k")):
    """Run the planner on built-in sample recipes."""
    from .sample import PACKAGES, RECIPES
    prefs = {"s1": 0.8, "s3": 0.5, "s6": 0.4}
    _show_plan(run_plan(RECIPES, k, prefs, PACKAGES, staples={"all-purpose flour"}),
               "Sample plan")


@app.command()
def tools():
    """List tool names exposed by the NYT and HEB MCP servers."""
    from .sources import heb, nyt
    for name, mod in (("NYT", nyt), ("HEB", heb)):
        try:
            with mod.server() as s:
                con.print(f"[bold]{name}[/]: {', '.join(s.tools())}")
        except Exception as e:
            con.print(f"[red]{name}: {e}[/]")


@app.command()
def doctor():
    """Check that keys, MCP servers, tool names and logins are all in place."""
    from .sources import heb, nyt
    from .sources.mcp_client import find_exe
    ok = True

    def row(good: bool, what: str, fix: str = "") -> None:
        nonlocal ok
        ok &= good
        con.print(f"  {'[green]ok[/]  ' if good else '[red]fix[/] '} {what}"
                  + (f"  [dim]{fix}[/]" if fix and not good else ""))

    con.print(f"[bold]Database[/] {db.DEFAULT_PATH.resolve()}")
    from . import llm
    ready, fix = llm.status()
    row(ready, f"model {llm.MODEL} via {llm.PROVIDER}", fix)
    row(bool(heb.STORE_ID), "HEB_STORE_ID is set", "run `mealagent stores <zip>`")
    for name, mod, expected, check_auth in (
            ("NYT", nyt, [nyt.T_SEARCH, nyt.T_GET, nyt.T_SAVED], nyt.auth_status),
            ("HEB", heb, [heb.T_SEARCH, heb.T_CART_GET, heb.T_CART_ADD_MANY], heb.session_status)):
        exe = mod.CMD.split()[0].strip('"')
        if not find_exe(exe):
            row(False, f"{name} server `{exe}` found", "run setup.ps1, or pip install -e .\\[live]")
            continue
        try:
            with mod.server() as s:
                have = set(s.tools())
                missing = [t for t in expected if t not in have]
                row(not missing, f"{name} server tools present",
                    f"missing {missing}; run `mealagent tools` and update .env")
                status = check_auth(s)
                authed = isinstance(status, dict) and bool(
                    status.get("authenticated")                        # HEB
                    or (status.get("cookie_configured") and status.get("user_id_configured")))
                row(authed, f"{name} login", f"run `mealagent login {name.lower()}`")
        except Exception as e:
            row(False, f"{name} server starts", str(e)[:200])
    con.print("[green]All set.[/]" if ok else "[yellow]Fix the items above, then re-run.[/]")


@app.command()
def stores(address: str = typer.Argument(..., help="zip code or address"),
           radius: int = 10):
    """List nearby HEB stores so you can set HEB_STORE_ID in .env."""
    from .sources import heb
    with heb.server() as s:
        found = heb.stores(s, address, radius)
    t = Table(show_edge=False)
    for c in ("store id", "name", "address", "miles"):
        t.add_column(c)
    for st in found:
        t.add_row(str(st.get("store_id") or st.get("id")), st.get("name", ""),
                  str(st.get("address", "")), str(st.get("distance_miles") or st.get("distance") or ""))
    con.print(t)
    con.print("Put your store's id in .env as [bold]HEB_STORE_ID[/].")


@login_app.command("nyt")
def login_nyt(cookie: str = typer.Option(..., prompt="NYT-S cookie value", hide_input=True),
              user_id: str = typer.Option(
                  "", prompt="Your NYT user number (Enter to skip)", show_default=False)):
    """Store your NYT Cooking session so `sync` can read your saved recipe box.

    In your browser, open cooking.nytimes.com while logged in, then DevTools (F12)
    > Application > Cookies > https://cooking.nytimes.com. Copy the NYT-S value.
    Your user number is the uid= in the nyt-jkidd cookie (or regi_id= in
    regi_cookie). It's only needed to sync your saved recipe box.
    """
    from .sources import nyt
    with nyt.server() as s:
        res = nyt.login(s, cookie.strip(), user_id.strip())
    res = res if isinstance(res, dict) else {}
    if res.get("verified") is False:
        con.print(f"[yellow]Saved, but NYT didn't accept it:[/] {res.get('detail', '')}")
    else:
        con.print("[green]NYT login saved.[/]")
    if not user_id.strip():
        con.print("[dim]No user number yet, so `sync` can't read your recipe box. "
                  "Run `mealagent login nyt` again once you have it.[/]")


@login_app.command("heb")
def login_heb():
    """Sign in to heb.com in your own Chrome (or Edge); the session is saved for cart access."""
    from .sources import heb_session
    con.print("A browser window will open on H-E-B's sign-in page. Sign in there.")
    state = heb_session.login(lambda: typer.prompt(
        "When you're signed in, press Enter here", default="", show_default=False))
    if heb_session.signed_in(state):
        con.print("[green]HEB login saved.[/]")
    else:
        con.print("[red]Didn't see an H-E-B sign-in. Run `mealagent login heb` again "
                  "and finish signing in before pressing Enter.[/]")
        raise typer.Exit(1)


@app.command()
def sync(pages: int = 5, offline_parse: bool = False,
         refresh: bool = typer.Option(False, help="re-download recipes already synced"),
         reparse: bool = typer.Option(False, help="re-parse stored recipes with the model, no download")):
    """Pull your NYT Cooking saved recipes and parse their ingredients.

    Safe to stop with Ctrl+C: each recipe is saved as it finishes, and the next
    run skips recipes that are already fully parsed."""
    conn = db.connect()
    if reparse:
        _reparse(conn)
        return
    from .sources import nyt
    done = {r[0] for r in conn.execute(
        """SELECT recipe_id FROM recipe_ingredient GROUP BY recipe_id
           HAVING SUM(raw NOT IN (SELECT raw FROM parse_cache)) = 0""")}
    with nyt.server() as s:
        saved = nyt.list_saved(s, pages)
        todo = [i for i in saved
                if refresh or str(i.get("id") or i.get("recipe_id")) not in done]
        con.print(f"{len(saved)} saved recipes, {len(saved) - len(todo)} already synced")
        for item in todo:
            rid = str(item.get("id") or item.get("recipe_id"))
            r = nyt.get(s, rid)
            db.upsert_recipe(conn, r, saved=True)
            parsed = normalize.parse_lines(conn, r["ingredient_lines"], use_llm=not offline_parse)
            db.set_ingredients(conn, r["id"], parsed)
            conn.commit()
            con.print(f"  ✓ {r['title']} ({len(parsed)} ingredients)")


def _reparse(conn) -> None:
    """Parse every stored recipe again, ignoring the cache, then drop product picks
    for item names that no longer appear and that you never confirmed."""
    recipes = conn.execute(
        """SELECT r.id, r.title FROM recipe r
           WHERE EXISTS (SELECT 1 FROM recipe_ingredient i WHERE i.recipe_id = r.id)""").fetchall()
    for r in recipes:
        lines = [x["raw"] for x in conn.execute(
            "SELECT raw FROM recipe_ingredient WHERE recipe_id=? ORDER BY line_no", (r["id"],))]
        conn.execute(f"DELETE FROM parse_cache WHERE raw IN ({','.join('?' * len(lines))})", lines)
        parsed = normalize.parse_lines(conn, lines)
        db.set_ingredients(conn, r["id"], parsed)
        conn.commit()
        con.print(f"  ✓ {r['title']} ({len(parsed)} ingredients)")
    gone = conn.execute(
        """DELETE FROM sku_pref WHERE confidence <= 0.5
           AND item NOT IN (SELECT item FROM recipe_ingredient WHERE item IS NOT NULL)""").rowcount
    conn.commit()
    if gone:
        con.print(f"[dim]Dropped {gone} product picks for item names that changed; "
                  "run `match` again on your next plan.[/]")


@app.command("plan")
def plan_cmd(k: int = typer.Option(4, "-k", help="number of recipes"),
             pool: int = typer.Option(30, help="top-N recipes by preference to consider"),
             max_minutes: Optional[int] = None,
             include: list[str] = typer.Option([], help="recipe id to force in"),
             waste_weight: float = 1.5, cost_weight: float = 0.05):
    """Pick k recipes that share ingredients and print the shopping list."""
    conn = db.connect()
    prefs = learn.recipe_preferences(conn)
    recipes = catalog.load_recipes(conn, max_minutes)
    recipes.sort(key=lambda r: prefs.get(r.id, 0), reverse=True)
    forced = [r for r in recipes if r.id in include]
    candidates = forced + [r for r in recipes if r not in forced][:pool]
    p = run_plan(candidates, k, prefs, catalog.load_packages(conn), catalog.load_pantry(conn),
                 catalog.load_staples(conn), Weights(waste_weight, cost_weight), include)
    cur = conn.execute("INSERT INTO plan (score) VALUES (?)", (p.score,))
    conn.executemany("INSERT INTO plan_recipe VALUES (?,?)",
                     [(cur.lastrowid, r.id) for r in p.recipes])
    conn.commit()
    _show_plan(p, f"Plan #{cur.lastrowid}")


def _load_plan(conn, plan_id: int):
    ids = [r[0] for r in conn.execute("SELECT recipe_id FROM plan_recipe WHERE plan_id=?", (plan_id,))]
    if not ids:
        raise typer.BadParameter(f"no plan #{plan_id}")
    recipes = [r for r in catalog.load_recipes(conn) if r.id in ids]
    return run_plan(recipes, len(recipes), {}, catalog.load_packages(conn),
                    catalog.load_pantry(conn), catalog.load_staples(conn))


@app.command()
def match(plan_id: Optional[int] = typer.Argument(None),
          all_recipes: bool = typer.Option(False, "--all", help="every ingredient in every recipe")):
    """Find HEB products for any ingredient in the plan without a saved product."""
    from .sources import heb
    conn = db.connect()
    if all_recipes:
        # Size each product for one recipe's need, not all recipes' combined need,
        # or the model would pick the biggest package.
        packages, pantry, staples = (catalog.load_packages(conn), catalog.load_pantry(conn),
                                     catalog.load_staples(conn))
        lines = [l for r in catalog.load_recipes(conn)
                 for l in shopping_list([r], packages, pantry, staples)]
    elif plan_id is not None:
        lines = _load_plan(conn, plan_id).lines
    else:
        raise typer.BadParameter("give a plan number, or --all")
    known = {r["item"] for r in conn.execute("SELECT item FROM sku_pref")}
    # One pick per item: "1 onion" and "1/2 cup onion" are two lines but one product.
    missing: dict = {}
    for l in lines:
        if l.item not in known and l.packages:
            missing.setdefault(l.item, l)
    con.print(f"{len(missing)} ingredients to match")
    lines_for = {r["item"]: r["raw"] for r in conn.execute(
        "SELECT item, raw FROM recipe_ingredient WHERE optional = 0 ORDER BY recipe_id, line_no")}
    with heb.server() as s:
        for l in missing.values():
            try:
                pick = heb.choose_product(s, l.item, f"{l.need:.0f} {l.base_unit}", lines_for.get(l.item, ""))
            except heb.AuthRequired as e:                # every other item would fail the same way
                con.print(f"[red]{e}[/]")
                raise typer.Exit(1)
            except Exception as e:                       # one bad item shouldn't stop the rest
                con.print(f"  [yellow]? {l.item}: skipped ({e})[/]")
                continue
            if not pick:
                con.print(f"  [yellow]? {l.item}: no matching product; pin one with "
                          f"`mealagent prefer {l.item} PRODUCT_ID`[/]")
                continue
            conn.execute(
                """INSERT OR REPLACE INTO sku_pref (item, product_id, sku_id, name, pkg_qty,
                   pkg_unit, price, confidence) VALUES (?,?,?,?,?,?,?,0.5)""",
                (l.item, pick["product_id"], pick["sku_id"], pick["name"], pick["pkg_qty"],
                 units.canon(pick["pkg_unit"]), pick["price"]))
            conn.commit()
            con.print(f"  ✓ {l.item} → {pick['name']} ({pick['pkg_qty']} {pick['pkg_unit']}, "
                      f"${pick['price']}) [dim]{pick['reason']}[/]")
    con.print("Re-run [bold]plan[/] to re-optimize with real package sizes.")


@app.command()
def cart(plan_id: int, yes: bool = typer.Option(False, "--yes", help="skip the prompt")):
    """Show what would be added to your HEB cart, then add it once you approve."""
    from .sources import heb
    conn = db.connect()
    p = _load_plan(conn, plan_id)
    prefs = {r["item"]: r for r in conn.execute("SELECT * FROM sku_pref")}
    adds, skipped = [], []
    for l in p.lines:
        if not l.packages:
            continue
        sp = prefs.get(l.item)
        (adds if sp else skipped).append((l, sp))
    t = Table(title=f"Add to HEB cart (plan #{plan_id})", show_edge=False)
    for c in ("qty", "product", "for"):
        t.add_column(c)
    for l, sp in adds:
        t.add_row(str(l.packages), sp["name"] or sp["product_id"], l.item)
    con.print(t)
    if skipped:
        con.print(f"[yellow]No product yet for: {', '.join(l.item for l, _ in skipped)} "
                  f"(run `mealagent match {plan_id}`)[/]")
    if not adds:
        return
    if not yes and not typer.confirm(f"Add {len(adds)} items to your HEB cart?"):
        raise typer.Abort()
    with heb.server() as s:
        heb.cart_add_many(s, [{"product_id": sp["product_id"], "sku_id": sp["sku_id"],
                               "quantity": l.packages} for l, sp in adds])
    conn.executemany(
        "INSERT INTO cart_event (plan_id, item, product_id, qty, action) VALUES (?,?,?,?,'proposed')",
        [(plan_id, l.item, sp["product_id"], l.packages) for l, sp in adds])
    for l in p.lines:                                 # leftovers become pantry stock
        if l.leftover > 0:
            conn.execute(
                """INSERT INTO pantry (item, qty, unit, expires_on) VALUES (?,?,?,date('now','+7 days'))
                   ON CONFLICT(item) DO UPDATE SET qty=excluded.qty, unit=excluded.unit,
                   expires_on=excluded.expires_on, updated_at=CURRENT_TIMESTAMP""",
                (l.item, l.leftover, l.base_unit))
    conn.execute("UPDATE plan SET status='carted' WHERE id=?", (plan_id,))
    conn.commit()
    con.print("[green]Added. Review it on heb.com, then run `mealagent review "
              f"{plan_id}` so it learns from your edits.[/]")


@app.command()
def review(plan_id: int):
    """Compare the HEB cart with what was proposed: kept items gain confidence, removed ones are noted."""
    from .sources import heb
    conn = db.connect()
    proposed = conn.execute(
        "SELECT item, product_id FROM cart_event WHERE plan_id=? AND action='proposed'",
        (plan_id,)).fetchall()
    with heb.server() as s:
        in_cart = {str(c.get("product_id") or c.get("id") or c.get("productId"))
                   for c in heb.cart_contents(s)}
    for row in proposed:
        action = "kept" if row["product_id"] in in_cart else "removed"
        learn.record_cart_feedback(conn, plan_id, row["item"], row["product_id"], action)
        con.print(f"  {action:8} {row['item']}")
    con.print("[dim]Swapped a product? Pin your choice with `mealagent prefer ITEM PRODUCT_ID`.[/]")


@app.command()
def prefer(item: str, product_id: str, pkg_qty: Optional[float] = None,
           pkg_unit: Optional[str] = None, price: Optional[float] = None, name: Optional[str] = None):
    """Pin the HEB product you want for an ingredient."""
    conn = db.connect()
    conn.execute("INSERT OR IGNORE INTO ingredient (item) VALUES (?)", (item,))
    learn.record_cart_feedback(conn, None, item, "", "swapped", {
        "product_id": product_id, "name": name, "pkg_qty": pkg_qty,
        "pkg_unit": units.canon(pkg_unit) if pkg_unit else None, "price": price})
    con.print(f"✓ {item} → {product_id}")


@app.command()
def cooked(recipe_id: str, rating: Optional[int] = typer.Option(None, "-r", min=1, max=5),
           again: Optional[bool] = typer.Option(None, "--again/--not-again"),
           skipped: bool = False, plan_id: Optional[int] = None):
    """Log that you cooked (or skipped) a recipe."""
    learn.log_cooked(db.connect(), recipe_id, plan_id, not skipped, rating, again)
    con.print("✓ logged")


@app.command()
def pantry(item: Optional[str] = typer.Argument(None), qty: Optional[float] = None,
           unit: str = "ea", staple: Optional[bool] = typer.Option(None, "--staple/--not-staple")):
    """Show the pantry, or set an item's quantity (0 = out of it)."""
    conn = db.connect()
    if item is None:
        for r in conn.execute("SELECT * FROM pantry ORDER BY item"):
            con.print(f"  {r['item']}: {r['qty']:g} {r['unit']}  [dim]{r['expires_on'] or ''}[/]")
        return
    conn.execute("INSERT OR IGNORE INTO ingredient (item) VALUES (?)", (item,))
    if staple is not None:
        conn.execute("UPDATE ingredient SET staple=? WHERE item=?", (int(staple), item))
    if qty is not None:
        amt, base = units.to_base(qty, unit)
        conn.execute(
            """INSERT INTO pantry (item, qty, unit) VALUES (?,?,?) ON CONFLICT(item) DO UPDATE
               SET qty=excluded.qty, unit=excluded.unit, updated_at=CURRENT_TIMESTAMP""",
            (item, amt, base))
    conn.commit()
    con.print("✓")


if __name__ == "__main__":
    app()
