"""Command line: sync -> plan -> match -> cart -> review -> log.

  mealagent demo                 try the planner on sample data, no accounts needed
  mealagent doctor               check your setup: keys, servers, tool names, logins
  mealagent stores ZIP           find your HEB store id
  mealagent login nyt|heb        sign in once (in a browser window)
  mealagent tools                list the tools both MCP servers expose (verify names)
  mealagent sync                 pull your NYT saved recipes, parse ingredients
  mealagent add URL              add a recipe from a link (any site with recipe data)
  mealagent plan -k 4            pick recipes, print shopping list, save as proposed
  mealagent match PLAN           find HEB products for ingredients that don't have one
  mealagent cart PLAN            show the cart diff, add to HEB cart after you approve
  mealagent review PLAN          after you edit the cart on heb.com, learn from it
  mealagent rate RECIPE 4        rate a recipe (when you cooked it comes from your orders)
  mealagent prefer ITEM ID       pin an HEB product for an ingredient
  mealagent pantry ITEM QTY UNIT record what's on hand (QTY 0 = out, buy it)
  mealagent ui                   open the planner in your browser
  mealagent app                  open it in its own window (closing it stops the server)
  mealagent shortcut             add a Meal Planner shortcut to the Desktop and Start menu
"""
from __future__ import annotations

import json
from typing import Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

load_dotenv()      # before our imports: db, llm and the sources read settings at import

from . import db, learn, normalize, service, units  # noqa: E402
from .optimizer import Weights, plan as run_plan  # noqa: E402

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
    row(bool(heb.store_id()), "HEB store chosen", "choose it on the page's Settings")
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
           radius: int = 10,
           use: str = typer.Option("", "--use", help="shop at this one of the stores listed (its id)")):
    """List nearby HEB stores, and choose yours with --use (the page's Settings has a map)."""
    from .sources import heb, heb_stores
    found = heb_stores.search(address, radius)
    if use:
        chosen = next((s for s in found if s["id"] == use), None)
        if not chosen:
            con.print(f"[red]No store {use} within {radius} miles of {address}.[/]")
            raise typer.Exit(1)
        db.set_setting(db.connect(), "heb_store", chosen)
        con.print(f"[green]Your store is now {chosen['name']}.[/]")
        return
    mine = heb.store_id()
    t = Table(show_edge=False)
    for c in ("store id", "name", "address", "miles"):
        t.add_column(c)
    for st in found:
        t.add_row(st["id"], st["name"] + (" (yours)" if st["id"] == mine else ""),
                  f"{st['street']}, {st['city']}", f"{st['miles']:.1f}" if st["miles"] is not None else "")
    con.print(t)
    con.print("Choose one in the page's Settings, or add [bold]--use <store id>[/] to this command.")


@login_app.command("nyt")
def login_nyt(paste: bool = typer.Option(False, "--paste", help="paste the cookie instead of signing in")):
    """Sign in to NYT Cooking in a browser window, so `sync` can read your saved recipe box.

    With --paste, copy it from your own browser instead. In your browser, open cooking.nytimes.com while logged in, then DevTools (F12)
    > Application > Cookies > https://cooking.nytimes.com. Copy the NYT-S value.
    Your user number is the uid= in the nyt-jkidd cookie (or regi_id= in
    regi_cookie). It's only needed to sync your saved recipe box.
    """
    from . import server
    from .sources import nyt, nyt_session
    if not paste:
        if server.VNC_PORT:
            con.print("Sign in from the planner's page instead: Settings > Sign in to NYT. "
                      "(Or use --paste here.)")
            raise typer.Exit(1)
        con.print("A browser window will open on NYT's sign-in page. Sign in there.")
        try:
            saved = nyt_session.login(lambda: typer.prompt(
                "When NYT shows you as signed in, press Enter here", default="", show_default=False))
        except nyt_session.NotSignedIn as e:
            con.print(f"[red]{e} Run `mealagent login nyt` again.[/]")
            raise typer.Exit(1)
        con.print(f"[green]NYT login saved.[/] {saved} recipes in your box.")
        return
    cookie = typer.prompt("NYT-S cookie value", hide_input=True)
    user_id = typer.prompt("Your NYT user number (Enter to skip)", default="", show_default=False)
    with nyt.server() as s:
        res = nyt.login(s, cookie.strip(), user_id.strip())
    res = res if isinstance(res, dict) else {}
    if res.get("verified") is False:
        con.print(f"[yellow]Saved, but NYT didn't accept it:[/] {res.get('detail', '')}")
    else:
        con.print("[green]NYT login saved.[/]")
    if not user_id.strip():
        con.print("[dim]No user number yet, so `sync` can't read your recipe box. "
                  "Run `mealagent login nyt --paste` again once you have it.[/]")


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
    service.sync_nyt(
        conn, pages, refresh, use_llm=not offline_parse,
        on_start=lambda saved, todo: con.print(f"{saved} saved recipes, {saved - todo} already synced"),
        on_recipe=lambda title, n: con.print(f"  ✓ {title} ({n} ingredients)"))


@app.command("add")
def add_recipe(url: str):
    """Add a recipe from a link (NYT Cooking or any site that publishes recipe data)."""
    from .sources.web_recipe import NotARecipe
    try:
        r = service.import_recipe(db.connect(), url)
    except NotARecipe as e:
        con.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    con.print(f"✓ {r['title']} ({r['ingredients']} ingredients)")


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
    plan_id, p = service.make_plan(db.connect(), k, pool, max_minutes, include,
                                   weights=Weights(waste_weight, cost_weight))
    _show_plan(p, f"Plan #{plan_id}")


def _load_plan(conn, plan_id: int):
    try:
        return service.load_plan(conn, plan_id)
    except service.NotFound as e:
        raise typer.BadParameter(str(e))


@app.command()
def match(plan_id: Optional[int] = typer.Argument(None),
          all_recipes: bool = typer.Option(False, "--all", help="every ingredient in every recipe")):
    """Find HEB products for any ingredient in the plan without a saved product."""
    from .sources import heb
    if plan_id is None and not all_recipes:
        raise typer.BadParameter("give a plan number, or --all")
    conn = db.connect()
    if plan_id is not None:
        _load_plan(conn, plan_id)                        # a clear error for a wrong number
    missing = service.lines_to_match(conn, None if all_recipes else plan_id)
    con.print(f"{len(missing)} ingredients to match")

    def show(item, pick, error):
        if error:
            con.print(f"  [yellow]? {item}: skipped ({error})[/]")
        elif not pick:
            con.print(f"  [yellow]? {item}: no matching product; pin one with "
                      f"`mealagent prefer {item} PRODUCT_ID`[/]")
        else:
            con.print(f"  ✓ {item} → {pick['name']} ({pick['pkg_qty']} {pick['pkg_unit']}, "
                      f"${pick['price']}) [dim]{pick['reason']}[/]")

    try:
        service.match(conn, missing, show)
    except heb.AuthRequired as e:
        con.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    con.print("Re-run [bold]plan[/] to re-optimize with real package sizes.")


@app.command()
def cart(plan_id: int, yes: bool = typer.Option(False, "--yes", help="skip the prompt")):
    """Show what would be added to your HEB cart, then add it once you approve."""
    conn = db.connect()
    p = _load_plan(conn, plan_id)
    adds, skipped = service.cart_items(conn, p)
    t = Table(title=f"Add to HEB cart (plan #{plan_id})", show_edge=False)
    for c in ("qty", "product", "for"):
        t.add_column(c)
    for l, sp in adds:
        t.add_row(str(l.packages), sp["name"] or sp["product_id"], l.item)
    con.print(t)
    if skipped:
        con.print(f"[yellow]No product yet for: {', '.join(l.item for l in skipped)} "
                  f"(run `mealagent match {plan_id}`)[/]")
    if not adds:
        return
    if not yes and not typer.confirm(f"Add {len(adds)} items to your HEB cart?"):
        raise typer.Abort()
    from .sources import heb
    try:
        res = service.add_to_cart(conn, plan_id, p)
    except heb.ToolError as e:
        con.print(f"[red]Nothing was added: {e}[/]")
        raise typer.Exit(1)
    for f in res["failed"]:
        con.print(f"  [yellow]not added: {f['item']} ({f['error']})[/]")
    con.print(f"[green]Added {len(res['added'])} items. Review it on heb.com, then run "
              f"`mealagent review {plan_id}` so it learns from your edits.[/]")


@app.command()
def review(plan_id: int):
    """Compare the HEB cart with what was proposed: kept items gain confidence, removed ones are noted."""
    for item, action in service.review_cart(db.connect(), plan_id):
        con.print(f"  {action:8} {item}")
    con.print("[dim]Swapped a product? Pin your choice with `mealagent prefer ITEM PRODUCT_ID`.[/]")


@app.command()
def ui(port: int = 8765, browser: bool = typer.Option(True, help="open your browser")):
    """Open the planner in your browser (served only to this computer)."""
    import threading
    import webbrowser

    import uvicorn

    from .web import create_app
    url = f"http://127.0.0.1:{port}"
    con.print(f"Meal planner at [bold]{url}[/]  (Ctrl+C to stop)")
    if browser:
        threading.Timer(1.0, webbrowser.open, (url,)).start()
    uvicorn.run(create_app(port), host="127.0.0.1", port=port, log_level="warning")


@app.command()
def serve(host: str = "0.0.0.0", port: int = 8765):
    """Serve the planner to your home network (see README, Docker). MEALAGENT_PASSWORD, if set, guards it."""
    import os

    import uvicorn

    from . import llm
    from .web import create_app
    password = os.environ.get("MEALAGENT_PASSWORD", "")
    if password and len(password) < 8:
        con.print("[red]MEALAGENT_PASSWORD is too short: use 8 or more characters, or leave it "
                  "blank for no password.[/]")
        raise typer.Exit(1)
    if not password:
        con.print("No password set: any device on this network can use the planner and its HEB account.")
    ready, fix = llm.status()
    if not ready:
        con.print(f"[yellow]The model isn't ready: {fix}. Until then, new recipes are read "
                  "roughly and HEB products can't be matched.[/]")
    con.print(f"Meal planner is serving on port {port}", highlight=False)
    uvicorn.run(create_app(port, password, network=True), host=host, port=port, log_level="warning")


@app.command()
def export(folder: str = typer.Argument("data", help="where to put the files")):
    """Copy your recipes, plans, pantry and NYT sign-in into a folder for the Docker server."""
    import shutil
    import sqlite3
    from pathlib import Path

    from .sources import heb_session
    out = Path(folder).resolve()
    copy = out / ".mealagent" / "mealagent.db"
    if copy.exists():
        con.print(f"[red]{copy} already exists; pick an empty folder.[/]")
        raise typer.Exit(1)
    copy.parent.mkdir(parents=True, exist_ok=True)
    source, dest = db.connect(), sqlite3.connect(copy)   # SQLite's own copy, safe while the app runs
    source.backup(dest)
    dest.close()
    source.close()
    con.print("  copied recipes, plans, pantry and HEB products")
    nyt_file = Path(".config") / "nyt-cooking-mcp" / "credentials.json"
    for src, rel, what in ((heb_session.QUERIES_PATH, Path(".mealagent") / "heb-queries.json", "HEB connection fix"),
                           (Path.home() / nyt_file, nyt_file, "NYT Cooking sign-in")):
        if src.is_file():
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out / rel)
            con.print(f"  copied {what}")
    con.print(f"Copied to {out}. It holds your NYT sign-in, so don't share it. "
              "You'll sign in to HEB again on the server.", highlight=False, soft_wrap=True)


@app.command("app")
def desktop_app():
    """Open the planner in its own window (no terminal needed; see `shortcut`)."""
    from .app import main
    main()


@app.command()
def shortcut():
    """Put a Meal Planner shortcut on your Desktop and in the Start menu (Windows)."""
    import subprocess
    import sys
    from importlib import resources
    from pathlib import Path

    if sys.platform != "win32":
        raise typer.BadParameter("shortcuts are for Windows; elsewhere run `mealagent app`")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    icon = Path(str(resources.files("mealagent").joinpath("ui/icon.ico")))
    project = Path(__file__).resolve().parents[1]
    script = f"""
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {{
  $lnk = $shell.CreateShortcut((Join-Path $dir 'Meal Planner.lnk'))
  $lnk.TargetPath = '{pythonw}'
  $lnk.Arguments = '-m mealagent.app'
  $lnk.WorkingDirectory = '{project}'
  $lnk.IconLocation = '{icon},0'
  $lnk.Description = 'Plan meals and fill your HEB cart'
  $lnk.Save()
  Write-Output (Join-Path $dir 'Meal Planner.lnk')
}}"""
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                         capture_output=True, text=True)
    if out.returncode:
        con.print(f"[red]{out.stderr.strip()}[/]")
        raise typer.Exit(1)
    for line in out.stdout.splitlines():
        con.print(f"✓ {line}")
    con.print("Open Meal Planner from your Desktop or Start menu; right-click it there to pin it.")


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
def rate(recipe_id: str, stars: int = typer.Argument(..., min=1, max=5),
         again: Optional[bool] = typer.Option(None, "--again/--not-again")):
    """Rate a recipe 1-5 (replaces your earlier rating)."""
    learn.rate(db.connect(), recipe_id, stars, again)
    con.print("✓ rated")


@app.command()
def pantry(item: Optional[str] = typer.Argument(None), qty: Optional[float] = None,
           unit: str = "ea", staple: Optional[bool] = typer.Option(None, "--staple/--not-staple")):
    """Show the pantry, or set an item's quantity (0 = out of it)."""
    conn = db.connect()
    if item is None:
        for r in conn.execute("SELECT * FROM pantry ORDER BY item"):
            amt = "enough" if r["qty"] is None else service.amount(r["qty"], r["unit"])
            con.print(f"  {r['item']}: {amt}  [dim]{r['expires_on'] or ''}[/]")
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
