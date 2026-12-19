"""The UI: `mealagent ui` serves one page and a small JSON API on 127.0.0.1, over
the same functions the commands use (service.py). `mealagent serve` offers the same
to your network, with or without a password (server.py).

The server can add to your HEB cart, so it only takes requests from its own
page: a Host header that isn't this server (DNS rebinding) or a write from
another site's page (CSRF) is refused, and writes must be JSON, which a page on
another site can't send here without the browser asking this server first.
With a password, the server's address can be anything, so instead of a Host list
every request needs the sign-in cookie, which a browser only sends to this server.
On a network without one, the Host must be a home-network address instead.
"""
from __future__ import annotations

import asyncio
import json
import threading
import uuid
from importlib import resources

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles

from . import catalog, db, learn, server, service
from .sources import heb as heb_links

def code_version() -> str:
    """When the planner's code last changed, so a launcher can tell a server started
    before an update (still running old code) from a current one."""
    from pathlib import Path
    pkg = Path(__file__).parent
    return str(max(int(f.stat().st_mtime) for f in [*pkg.rglob("*.py"), *pkg.glob("ui/*"), pkg / "schema.sql"]))


STARTED_WITH = code_version()
JOBS: dict[str, dict] = {}
_job_lock = threading.Lock()
SIGN_IN_HINT = "HEB needs you to sign in."
NYT_SIGN_IN_HINT = "NYT Cooking needs you to sign in."
# The window you sign in to HEB or NYT with, or fix the HEB connection with. state: idle | waiting | saving
WINDOW: dict = {"state": "idle", "kind": None, "error": None, "cancel": False, "found": []}
_window_done = threading.Event()


def _plan_json(conn, plan_id: int, p) -> dict:
    row = conn.execute("SELECT created_at, status FROM plan WHERE id=?", (plan_id,)).fetchone()
    info = {r["id"]: r for r in conn.execute(
        "SELECT id, url, image, author, rating, rating_count FROM recipe")}
    prefs = {r["item"]: r for r in conn.execute("SELECT * FROM sku_pref")}
    covered = catalog.covered_by(conn)
    lines = []
    for l in p.lines:
        sp = prefs.get(l.item)
        lines.append({
            "item": l.item, "need": service.amount(l.need, l.base_unit),
            "on_hand": service.amount(l.on_hand, l.base_unit) if l.on_hand else "",
            "buy": l.packages, "product": sp["name"] if sp else None,
            "product_id": sp["product_id"] if sp else None,
            "product_url": heb_links.product_url(sp["product_id"], sp["name"]) if sp else None,
            "price": sp["price"] if sp else None, "cost": l.cost,
            "leftover": service.amount(l.leftover, l.base_unit) if l.leftover > 1e-6 else "",
            "waste": round(l.waste_frac, 2), "used_by": l.used_by, "note": l.note,
            "recipe_unit": l.base_unit, "your_count": l.note == "your count", "optional": l.optional,
            "pkg_qty": sp["pkg_qty"] if sp else None, "pkg_unit": sp["pkg_unit"] if sp else None,
            # The package is sold in units the recipe can't be converted to, so the
            # planner assumed one package; setting its size fixes that.
            "size_unknown": l.note.startswith("recipe uses")})
    return {
        "id": plan_id, "created_at": row["created_at"],
        # A draft until you add it to your cart; then it's saved, dated that day.
        "status": "ordered" if row["status"] in service.ORDERED else "draft",
        "ordered_via": {"carted": "cart", "listed": "list"}.get(row["status"]),
        "score": round(p.score, 2), "cost": round(p.cost, 2), "waste": round(p.waste, 2),
        "recipes": [{"id": r.id, "title": r.title, "minutes": r.minutes, "tags": r.tags,
                     **{k: info[r.id][k] for k in ("url", "image", "author", "rating", "rating_count")}}
                    for r in p.recipes],
        "lines": lines,
        "unmatched": sum(1 for l in lines if l["buy"] and not l["product"]),
        "not_buying": [{"item": l["item"], "why": f"covered by {covered[l['item']]}"
                        if l["item"] in covered else "you set 0" if l["note"] == "your count"
                        else "in your pantry"}
                       for l in lines if not l["buy"] and l["note"] != "counted on the other line"],
    }


def _error(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status)


def _outdated(text: str) -> bool:
    """HEB rejected one of the server's query ids as no longer valid."""
    return "Persisted query" in text or "PersistedQuery" in text


def _heb_failure(e: Exception) -> JSONResponse:
    """A failed HEB request, in words. HEB rotating its query ids is the usual cause,
    and the page can fix that ("Fix HEB connection")."""
    text = str(e)
    if _outdated(text):
        return _error(502, "HEB changed its website, so the planner needs HEB's new address "
                           "for this. Nothing was added to your cart.", repair=True)
    return _error(502, f"HEB didn't accept the request. Nothing was added to your cart. ({text[:200]})")


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    return _error(500, f"Something went wrong: {type(exc).__name__}: {str(exc)[:200]}")


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def index(request: Request) -> Response:
    return HTMLResponse(resources.files("mealagent").joinpath("ui/index.html").read_text("utf-8"),
                        headers={"Content-Security-Policy": "frame-ancestors 'none'"})


def screen(request: Request) -> Response:
    """The HEB window on the server's virtual screen, shown inside the page."""
    return HTMLResponse(resources.files("mealagent").joinpath("ui/screen.html").read_text("utf-8"),
                        headers={"Content-Security-Policy": "frame-ancestors 'self'"})


async def signin(request: Request) -> Response:
    """Trade the password for the cookie every other request needs."""
    password = request.app.state.password
    given = str((await _body(request)).get("password") or "")
    if password and not await run_in_threadpool(server.password_ok, given, password):
        return _error(403, "That's not the password.")
    resp = JSONResponse({"ok": True})
    if password:
        https = (request.headers.get("x-forwarded-proto") or request.url.scheme) == "https"
        resp.set_cookie(server.COOKIE, server.token(password), max_age=365 * 86400, httponly=True,
                        samesite="lax", secure=https)
    return resp


def icon(request: Request) -> Response:
    name = "icon.ico" if request.url.path.endswith(".ico") else "icon.png"
    data = resources.files("mealagent").joinpath(f"ui/{name}").read_bytes()
    return Response(data, media_type="image/x-icon" if name.endswith(".ico") else "image/png",
                    headers={"Cache-Control": "max-age=86400"})


async def open_link(request: Request) -> Response:
    """Open a web page in your default browser (the app window is Edge, whatever
    your default is). Only http(s) links, and like every write, only from this page."""
    import webbrowser
    from urllib.parse import urlparse
    if request.app.state.network:                        # a server: it has no browser of yours
        return _error(400, "links open in your own browser here")
    url = str((await _body(request)).get("url") or "")
    if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
        return _error(400, "only web links open this way")
    await run_in_threadpool(webbrowser.open, url)
    return JSONResponse({"ok": True})


def version(request: Request) -> Response:
    return JSONResponse({"code": STARTED_WITH})


def latest(request: Request) -> Response:
    conn = db.connect()
    plan_id = service.latest_plan_id(conn)
    if plan_id is None:
        return JSONResponse(None)
    return JSONResponse(_plan_json(conn, plan_id, service.load_plan(conn, plan_id)))


def get_plan(request: Request) -> Response:
    conn = db.connect()
    plan_id = request.path_params["plan_id"]
    try:
        return JSONResponse(_plan_json(conn, plan_id, service.load_plan(conn, plan_id)))
    except service.NotFound as e:
        return _error(404, str(e))


async def new_plan(request: Request) -> Response:
    b = await _body(request)
    conn = db.connect()
    try:
        plan_id, p = service.make_plan(
            conn, k=int(b.get("k") or 4), max_minutes=b.get("max_minutes") or None,
            include=[str(i) for i in b.get("include", [])],
            exclude=[str(i) for i in b.get("exclude", [])])
    except ValueError as e:                              # not enough recipes for k
        return _error(400, str(e))
    return JSONResponse(_plan_json(conn, plan_id, p))


def recipes(request: Request) -> Response:
    conn = db.connect()
    prefs = learn.recipe_preferences(conn)
    removed = request.query_params.get("removed") == "1"     # the ones you can restore
    rows = conn.execute(
        """SELECT r.id, r.title, r.url, r.total_minutes, r.tags, r.saved, r.image, r.author,
                  r.rating AS site_rating, r.rating_count,
                  (SELECT stars FROM rating y WHERE y.recipe_id = r.id) AS rating,
                  (SELECT again FROM rating y WHERE y.recipe_id = r.id) AS again,
                  (SELECT MAX(p.created_at) FROM plan_recipe pr JOIN plan p ON p.id = pr.plan_id
                   WHERE pr.recipe_id = r.id AND p.status IN ('carted', 'listed', 'done')) AS last_cooked,
                  (SELECT COUNT(*) FROM recipe_ingredient i WHERE i.recipe_id = r.id) AS n_ingredients
           FROM recipe r WHERE (r.removed > 0) = ? ORDER BY r.title""", (removed,)).fetchall()
    return JSONResponse([{
        "id": r["id"], "title": r["title"], "url": r["url"], "minutes": r["total_minutes"],
        "tags": json.loads(r["tags"] or "[]"), "saved": bool(r["saved"]), "rating": r["rating"],
        "again": bool(r["again"]),
        "last_cooked": r["last_cooked"], "ingredients": r["n_ingredients"],
        "image": r["image"], "author": r["author"], "site_rating": r["site_rating"],
        "rating_count": r["rating_count"], "source": "web" if r["id"].startswith("web-") else "nyt",
        "preference": round(prefs.get(r["id"], 0), 2)} for r in rows])


async def rate(request: Request) -> Response:
    """Your 1-5 rating for a recipe, replacing any earlier one."""
    b = await _body(request)
    stars = b.get("rating")
    if stars not in (1, 2, 3, 4, 5) or isinstance(stars, bool):
        return _error(400, "pick 1 to 5 stars")
    rid = request.path_params["recipe_id"]
    conn = db.connect()
    if not conn.execute("SELECT 1 FROM recipe WHERE id=?", (rid,)).fetchone():
        return _error(404, "no such recipe")
    learn.rate(conn, rid, stars, b.get("again"))
    return JSONResponse({"ok": True})


async def read_text(request: Request) -> Response:
    """What a pasted recipe looks like to the planner, for you to check before adding."""
    from .sources.web_recipe import NotARecipe, parse_text
    text = str((await _body(request)).get("text") or "")
    try:
        r = parse_text(text)
    except NotARecipe as e:
        return _error(400, str(e))
    return JSONResponse({"title": r["title"], "ingredients": r["ingredient_lines"],
                         "minutes": r["total_minutes"], "servings": r["servings"]})


async def start_import_text(request: Request) -> Response:
    """Add a pasted recipe, as you checked it; its ingredients are parsed like any recipe's."""
    b = await _body(request)
    lines = b.get("ingredients")
    if not isinstance(lines, list) or not all(isinstance(l, str) for l in lines):
        return _error(400, "ingredients must be a list of lines")
    if not any(l.strip() for l in lines):
        return _error(400, "add at least one ingredient")
    try:
        minutes = int(b["minutes"]) if b.get("minutes") not in (None, "") else None
        servings = float(b["servings"]) if b.get("servings") not in (None, "") else None
    except (TypeError, ValueError):
        return _error(400, "time and servings must be numbers")

    def work(job):
        job["total"] = 1
        r = service.import_text(db.connect(), str(b.get("title") or ""), lines, minutes, servings,
                                on_note=lambda text: job.setdefault("notes", []).append(text))
        job["items"].append({"item": r["title"], "detail": f"{r['ingredients']} ingredients",
                             "recipe_id": r["id"], "error": None})

    return _start_job("recipe import", work)


def plan_history(request: Request) -> Response:
    return JSONResponse(service.history(db.connect()))


async def clear_history(request: Request) -> Response:
    """Forget ordered plans (and, if asked, ratings). The page asks you to confirm first."""
    b = await _body(request)
    if b.get("confirm") is not True:
        return _error(400, "confirm clearing your history first")
    removed = service.clear_history(db.connect(), ratings=b.get("ratings") is True)
    return JSONResponse({"removed": removed})


def _start_job(kind: str, work) -> Response:
    """Run work(job) on a background thread; the page polls /api/jobs/{id}. One at a
    time, since each runs the local model or HEB's server."""
    with _job_lock:
        running = next((j for j in JOBS.values() if not j["done"]), None)
        if running:
            return _error(409, f"wait for the {running['kind']} that's running to finish")
        job = {"id": uuid.uuid4().hex, "kind": kind, "items": [], "total": None, "done": False,
               "error": None, "sign_in": False}
        JOBS[job["id"]] = job

    def run():
        from .sources import heb
        from .sources.web_recipe import NotARecipe
        try:
            work(job)
        except heb.AuthRequired:
            job["error"], job["sign_in"] = SIGN_IN_HINT, True
        except NotARecipe as e:
            job["error"] = str(e)
        except Exception as e:
            job["error"] = f"{type(e).__name__}: {e}"
        finally:
            job["done"] = True

    threading.Thread(target=run, daemon=True).start()
    return JSONResponse(job)


async def start_match(request: Request) -> Response:
    b = await _body(request)
    plan_id = None if b.get("all") else request.path_params["plan_id"]

    def work(job):
        conn = db.connect()                              # on the job's own thread
        missing = service.lines_to_match(conn, plan_id)
        job["total"] = len(missing)
        service.match(conn, missing, lambda item, pick, error: job["items"].append(
            {"item": item, "product": pick["name"] if pick else None,
             "price": pick["price"] if pick else None, "error": error}))

    return _start_job("product search", work)


async def start_sync(request: Request) -> Response:
    """Pull your NYT saved recipes and parse new ones."""
    from .sources.mcp_client import AuthRequired

    def work(job):
        def started(saved, todo):
            job["total"], job["saved"] = todo, saved
        try:
            service.sync_nyt(
                db.connect(), on_start=started,
                on_recipe=lambda title, n: job["items"].append(
                    {"item": title, "detail": f"{n} ingredients", "error": None}),
                on_note=lambda text: job.setdefault("notes", []).append(text))
        except AuthRequired:
            job["error"], job["sign_in"] = NYT_SIGN_IN_HINT, "nyt"

    return _start_job("NYT sync", work)


async def start_import(request: Request) -> Response:
    """Add a recipe from a link."""
    from .sources.mcp_client import AuthRequired
    url = str((await _body(request)).get("url") or "").strip()
    if not url:
        return _error(400, "paste a link to a recipe")

    def work(job):
        job["total"] = 1
        try:
            r = service.import_recipe(
                db.connect(), url, on_note=lambda text: job.setdefault("notes", []).append(text))
        except AuthRequired:                             # only NYT links can need this
            job["error"], job["sign_in"] = NYT_SIGN_IN_HINT, "nyt"
            return
        job["items"].append({"item": r["title"], "detail": f"{r['ingredients']} ingredients",
                             "recipe_id": r["id"], "error": None})

    return _start_job("recipe import", work)


def get_job(request: Request) -> Response:
    job = JOBS.get(request.path_params["job_id"])
    return JSONResponse(job) if job else _error(404, "no such job")


def cart_preview(request: Request) -> Response:
    conn = db.connect()
    plan_id = request.path_params["plan_id"]
    try:
        p = service.load_plan(conn, plan_id)
    except service.NotFound as e:
        return _error(404, str(e))
    adds, skipped = service.cart_items(conn, p)
    return JSONResponse({
        "adds": [{"item": l.item, "qty": l.packages, "product": sp["name"],
                  "price": sp["price"]} for l, sp in adds],
        "skipped": [l.item for l in skipped]})


async def add_to_cart(request: Request) -> Response:
    from .sources import heb
    b = await _body(request)
    if b.get("confirm") is not True:                     # the page sends this after you approve
        return _error(400, "confirm the list first")
    conn = db.connect()
    plan_id = request.path_params["plan_id"]
    try:
        p = service.load_plan(conn, plan_id)
    except service.NotFound as e:
        return _error(404, str(e))
    try:
        # Off the event loop: starting the HEB server and its requests take seconds.
        # SQLite connections can't cross threads, so the worker opens its own.
        added = await run_in_threadpool(lambda: service.add_to_cart(db.connect(), plan_id, p))
    except heb.AuthRequired:
        return _error(401, SIGN_IN_HINT)
    except heb.ToolError as e:
        return _heb_failure(e)
    return JSONResponse({"added": len(added["added"]), "failed": added["failed"],
                         "repair": any(_outdated(f["error"]) for f in added["failed"])})


def list_preview(request: Request) -> Response:
    """What Add to HEB list would make: the list's name and its items."""
    conn = db.connect()
    try:
        p = service.load_plan(conn, request.path_params["plan_id"])
    except service.NotFound as e:
        return _error(404, str(e))
    return JSONResponse({"name": service.week_name(), "items": service.list_items(conn, p)})


async def add_to_list(request: Request) -> Response:
    """Make the plan's HEB list, after you confirmed it on the page."""
    from .sources import heb
    if (await _body(request)).get("confirm") is not True:
        return _error(400, "confirm the list first")
    plan_id = request.path_params["plan_id"]
    conn = db.connect()
    try:
        p = service.load_plan(conn, plan_id)
    except service.NotFound as e:
        return _error(404, str(e))
    try:
        made = await run_in_threadpool(lambda: service.add_to_list(db.connect(), plan_id, p))
    except heb.AuthRequired:
        return _error(401, SIGN_IN_HINT)
    except heb.ToolError as e:
        return _error(502, f"HEB didn't make the list. Nothing was saved. ({str(e)[:200]})")
    return JSONResponse(made)


def review(request: Request) -> Response:
    from .sources import heb
    try:
        out = service.review_cart(db.connect(), request.path_params["plan_id"])
    except heb.AuthRequired:
        return _error(401, SIGN_IN_HINT)
    except heb.ToolError as e:
        return _heb_failure(e)
    return JSONResponse([{"item": i, "action": a} for i, a in out])


def heb_status(request: Request) -> Response:
    from .sources import heb_session, nyt_session
    return JSONResponse({**heb_session.status(), "window": WINDOW["state"], "kind": WINDOW["kind"],
                         "error": WINDOW["error"], "found": WINDOW["found"],
                         "screen": bool(server.VNC_PORT), "nyt_signed_in": nyt_session.signed_in(),
                         "store": heb_links.store()})


def find_stores(request: Request) -> Response:
    """H-E-B stores near an address, city or zip."""
    from .sources import heb_stores
    near = request.query_params.get("near", "").strip()[:200]
    if not near:
        return JSONResponse([])
    try:
        return JSONResponse(heb_stores.search(near))
    except (heb_links.ToolError, heb_links.AuthRequired) as e:
        return _error(502, f"H-E-B's store search didn't answer. ({str(e)[:200]})")


async def choose_store(request: Request) -> Response:
    """Shop at this store from now on: searches, prices and lists use it."""
    b = await _body(request)
    if not str(b.get("id") or "").isdigit():
        return _error(400, "choose a store")
    keep = {k: str(b[k])[:200] for k in ("id", "name", "street", "city", "zip") if b.get(k)}
    url = str(b.get("url") or "")
    if url.startswith("https://www.heb.com/"):
        keep["url"] = url[:300]
    db.set_setting(db.connect(), "heb_store", keep)
    return JSONResponse(keep)


async def sign_out(request: Request) -> Response:
    """Forget the saved HEB or NYT sign-in."""
    from .sources import heb_session, nyt_session
    site = {"heb": heb_session, "nyt": nyt_session}.get((await _body(request)).get("site"))
    if not site:
        return _error(400, "sign out of heb or nyt")
    if WINDOW["state"] != "idle":
        return _error(409, "finish or cancel the open sign-in window first")
    if any(not j["done"] for j in JOBS.values()):
        return _error(409, "wait for what's running to finish first")
    try:
        await run_in_threadpool(site.logout)
    except nyt_session.NotSignedIn as e:
        return _error(400, str(e))
    except OSError as e:                                 # the browser still holds its cookies
        return _error(500, f"Couldn't remove the sign-in: {e}")
    return heb_status(request)


def _run_window(kind: str, url: str | None) -> None:
    """Hold a window open in your browser until you press done or cancel on the page (or
    15 minutes pass): to sign in to HEB or NYT, or to record HEB's current query ids."""
    from .sources import heb_session, nyt_session
    try:
        if kind in ("login", "nyt"):
            site = heb_session if kind == "login" else nyt_session
            site.login(lambda: _window_done.wait(timeout=900) and not WINDOW["cancel"])
        else:
            found = heb_session.capture_queries(
                url, lambda: (None if not _window_done.is_set() else not WINDOW["cancel"]))
            WINDOW["found"] = sorted(found)
        WINDOW["error"] = None
    except nyt_session.NotSignedIn as e:
        WINDOW["error"] = str(e)
    except Exception as e:
        WINDOW["error"] = f"{type(e).__name__}: {e}"
    finally:
        WINDOW["state"] = "idle"


def _open_window(kind: str, url: str | None = None) -> Response:
    if WINDOW["state"] != "idle":
        return _error(409, "a sign-in window is already open")
    WINDOW.update(state="waiting", kind=kind, error=None, cancel=False, found=[])
    _window_done.clear()
    threading.Thread(target=_run_window, args=(kind, url), daemon=True).start()
    return JSONResponse({"window": "waiting", "kind": kind})


async def heb_login(request: Request) -> Response:
    """Open your browser on HEB's sign-in page, the same window `mealagent login heb` uses."""
    return _open_window("login")


async def nyt_login(request: Request) -> Response:
    """Open your browser on NYT's sign-in page."""
    return _open_window("nyt")


async def heb_repair(request: Request) -> Response:
    """Open HEB on a cheap item from your list, so the page's own add-to-cart shows
    which query ids HEB uses now."""
    from urllib.parse import quote_plus
    b = await _body(request)
    conn = db.connect()
    item = None
    if b.get("plan_id"):
        try:
            adds, _ = service.cart_items(conn, service.load_plan(conn, int(b["plan_id"])))
        except service.NotFound:
            adds = []
        priced = sorted((sp for _, sp in adds if sp["name"]), key=lambda sp: sp["price"] or 99)
        item = priced[0]["name"] if priced else None
    url = f"https://www.heb.com/search?q={quote_plus(item)}" if item else "https://www.heb.com/"
    resp = _open_window("repair", url)
    if resp.status_code == 200:
        return JSONResponse({"window": "waiting", "kind": "repair", "item": item})
    return resp


async def window_done(request: Request) -> Response:
    """You're done in the HEB window: save what it has (sign-in or query ids) and close it."""
    if WINDOW["state"] != "waiting":
        return _error(409, "no sign-in window is open")
    WINDOW["state"] = "saving"
    _window_done.set()
    for _ in range(120):                                 # saving takes a few seconds
        if WINDOW["state"] == "idle":
            break
        await asyncio.sleep(0.5)
    return heb_status(request)


async def window_cancel(request: Request) -> Response:
    """Close the HEB window without saving."""
    if WINDOW["state"] == "waiting":
        WINDOW["cancel"] = True
        _window_done.set()
    return JSONResponse({"ok": True})


def get_pantry(request: Request) -> Response:
    return JSONResponse(service.pantry(db.connect()))


async def set_pantry(request: Request) -> Response:
    b = await _body(request)
    item = str(b.get("item") or "").strip()
    if not item:
        return _error(400, "name the ingredient")
    qty = b.get("qty")
    if qty in ("", None):
        qty = None
    else:
        try:
            qty = float(qty)
        except (TypeError, ValueError):
            return _error(400, "the amount must be a number")
        if qty < 0:
            return _error(400, "the amount can't be negative")
    covers = b.get("covers")
    if covers is not None and not (isinstance(covers, list) and all(isinstance(c, str) for c in covers)):
        return _error(400, "covers must be a list of ingredient names")
    service.set_pantry(db.connect(), item, qty, str(b.get("unit") or "ea"), b.get("expires_on"), covers)
    return JSONResponse(service.pantry(db.connect()))


async def remove_pantry(request: Request) -> Response:
    b = await _body(request)
    service.remove_pantry(db.connect(), str(b.get("item") or ""))
    return JSONResponse(service.pantry(db.connect()))


async def set_staple(request: Request) -> Response:
    b = await _body(request)
    if not b.get("item"):
        return _error(400, "name the ingredient")
    service.set_staple(db.connect(), str(b["item"]), bool(b.get("staple")))
    return JSONResponse(service.pantry(db.connect()))


def suggest_covers(request: Request) -> Response:
    item = request.query_params.get("item", "").strip()
    return JSONResponse({"suggested": service.suggest_covers(db.connect(), item) if item else []})


async def set_package_size(request: Request) -> Response:
    b = await _body(request)
    try:
        qty = float(b.get("pkg_qty"))
    except (TypeError, ValueError):
        return _error(400, "the package size must be a number")
    if qty <= 0 or not b.get("item") or not b.get("pkg_unit"):
        return _error(400, "give the item, and a size above 0 with its unit")
    service.set_package_size(db.connect(), str(b["item"]), qty, str(b["pkg_unit"]))
    return JSONResponse({"ok": True})


async def set_buy(request: Request) -> Response:
    b = await _body(request)
    n = b.get("packages")
    if n is not None and (not isinstance(n, int) or isinstance(n, bool) or n < 0 or n > 99):
        return _error(400, "buy a whole number from 0 to 99, or leave it blank")
    if not b.get("item"):
        return _error(400, "name the item")
    conn = db.connect()
    plan_id = request.path_params["plan_id"]
    try:
        service.load_plan(conn, plan_id)
    except service.NotFound as e:
        return _error(404, str(e))
    service.set_buy(conn, plan_id, str(b["item"]), n)
    return JSONResponse(_plan_json(conn, plan_id, service.load_plan(conn, plan_id)))


async def remove_recipe(request: Request) -> Response:
    b = await _body(request)
    rid = request.path_params["recipe_id"]
    if not db.connect().execute("SELECT 1 FROM recipe WHERE id=?", (rid,)).fetchone():
        return _error(404, "no such recipe")
    service.remove_recipe(db.connect(), rid, b.get("removed", True) is not False)
    return JSONResponse({"ok": True})


def search_products(request: Request) -> Response:
    from .sources import heb
    q = request.query_params.get("q", "").strip()
    if not q:
        return JSONResponse([])
    try:
        return JSONResponse(service.search_products(q))
    except heb.AuthRequired:
        return _error(401, SIGN_IN_HINT)
    except heb.ToolError as e:
        return _heb_failure(e)


async def pin_product(request: Request) -> Response:
    b = await _body(request)
    product = b.get("product") or {}
    if not b.get("item") or not product.get("product_id"):
        return _error(400, "choose a product")
    service.pin_product(db.connect(), str(b["item"]), product)
    return JSONResponse({"ok": True})


async def screen_socket(ws) -> None:
    """The virtual screen's data, only while an HEB window is open for you."""
    await server.relay(ws, lambda: bool(server.VNC_PORT) and WINDOW["state"] == "waiting")


# What a browser may fetch before you've given the password.
OPEN_PATHS = {"/api/signin", "/api/version", "/icon.png", "/favicon.ico"}


def create_app(port: int, password: str | None = None, network: bool = False):
    """The app, for this computer only, or with `network` for every device on yours,
    which a password can guard."""
    local = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def guard(scope, receive, send, app):
        request = HTTPConnection(scope)
        socket = scope["type"] == "websocket"

        async def refuse(response):
            if socket:
                return await send({"type": "websocket.close", "code": 1008})
            return await response(scope, receive, send)

        host = request.headers.get("host")
        if not network and host not in local:
            return await refuse(_error(403, "unknown host"))
        if network and not password and not server.home_address(host):
            return await refuse(_error(403, f"{host} isn't a home-network address. If it's yours, add "
                                            "it to MEALAGENT_HOSTS in .env, or set MEALAGENT_PASSWORD."))
        # A reverse proxy may pass on its own name for this server and put yours here.
        hosts = {host, request.headers.get("x-forwarded-host")} if network else local
        origin = request.headers.get("origin")
        if socket or scope["method"] not in ("GET", "HEAD"):
            if (origin or socket) and (origin or "").split("://", 1)[-1] not in hosts:
                return await refuse(_error(403, "requests from other sites are refused"))
        if password and scope["path"] not in OPEN_PATHS and not server.signed_in(
                request.cookies.get(server.COOKIE), password):
            if scope["path"] == "/" and not socket:
                page = resources.files("mealagent").joinpath("ui/signin.html").read_text("utf-8")
                return await refuse(HTMLResponse(page, headers={"Cache-Control": "no-store"}))
            return await refuse(_error(403, "Sign in to the planner first.", password=True))
        if not socket and scope["method"] not in ("GET", "HEAD"):
            if not request.headers.get("content-type", "").startswith("application/json"):
                return await _error(415, "send JSON")(scope, receive, send)
        return await app(scope, receive, send)

    inner = Starlette(exception_handlers={Exception: _unexpected}, routes=[
        Route("/", index),
        Route("/api/signin", signin, methods=["POST"]),
        Route("/screen", screen),
        WebSocketRoute("/screen/ws", screen_socket),
        *([Mount("/screen/novnc", StaticFiles(directory=server.NOVNC, follow_symlink=True))]
          if server.VNC_PORT else []),
        Route("/icon.png", icon),
        Route("/api/version", version),
        Route("/api/open", open_link, methods=["POST"]),
        Route("/favicon.ico", icon),
        Route("/api/plans/latest", latest),
        Route("/api/plans", new_plan, methods=["POST"]),
        Route("/api/plans/{plan_id:int}", get_plan),
        Route("/api/plans/{plan_id:int}/match", start_match, methods=["POST"]),
        Route("/api/plans/{plan_id:int}/cart", cart_preview),
        Route("/api/plans/{plan_id:int}/cart", add_to_cart, methods=["POST"]),
        Route("/api/plans/{plan_id:int}/review", review, methods=["POST"]),
        Route("/api/plans/{plan_id:int}/list", list_preview),
        Route("/api/plans/{plan_id:int}/list", add_to_list, methods=["POST"]),
        Route("/api/jobs/{job_id}", get_job),
        Route("/api/heb", heb_status),
        Route("/api/heb/login", heb_login, methods=["POST"]),
        Route("/api/stores", find_stores),
        Route("/api/store", choose_store, methods=["POST"]),
        Route("/api/signout", sign_out, methods=["POST"]),
        Route("/api/nyt/login", nyt_login, methods=["POST"]),
        Route("/api/heb/repair", heb_repair, methods=["POST"]),
        Route("/api/heb/window/done", window_done, methods=["POST"]),
        Route("/api/heb/window/cancel", window_cancel, methods=["POST"]),
        Route("/api/recipes", recipes),
        Route("/api/pantry", get_pantry),
        Route("/api/pantry", set_pantry, methods=["POST"]),
        Route("/api/pantry/remove", remove_pantry, methods=["POST"]),
        Route("/api/staples", set_staple, methods=["POST"]),
        Route("/api/substitutes", suggest_covers),
        Route("/api/products", search_products),
        Route("/api/products/pin", pin_product, methods=["POST"]),
        Route("/api/products/size", set_package_size, methods=["POST"]),
        Route("/api/plans/{plan_id:int}/buy", set_buy, methods=["POST"]),
        Route("/api/recipes/{recipe_id}/rate", rate, methods=["POST"]),
        Route("/api/plans/history", plan_history),
        Route("/api/plans/history/clear", clear_history, methods=["POST"]),
        Route("/api/recipes/sync", start_sync, methods=["POST"]),
        Route("/api/recipes/{recipe_id}/remove", remove_recipe, methods=["POST"]),
        Route("/api/recipes/import", start_import, methods=["POST"]),
        Route("/api/recipes/read-text", read_text, methods=["POST"]),
        Route("/api/recipes/import-text", start_import_text, methods=["POST"]),
    ])
    inner.state.password, inner.state.network = password, network

    async def app(scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await inner(scope, receive, send)
        return await guard(scope, receive, send, inner)

    return app
