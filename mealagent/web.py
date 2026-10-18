"""The local UI: `mealagent ui` serves one page and a small JSON API on
127.0.0.1, over the same functions the commands use (service.py).

The server can add to your HEB cart, so it only takes requests from its own
page: a Host header that isn't this server (DNS rebinding) or a write from
another site's page (CSRF) is refused, and writes must be JSON, which a page on
another site can't send here without the browser asking this server first.
"""
from __future__ import annotations

import asyncio
import json
import threading
import uuid
from importlib import resources

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import catalog, db, learn, service

JOBS: dict[str, dict] = {}
_job_lock = threading.Lock()
SIGN_IN_HINT = "HEB needs you to sign in."
# The HEB window you sign in with, or fix the connection with. state: idle | waiting | saving
WINDOW: dict = {"state": "idle", "kind": None, "error": None, "cancel": False, "found": []}
_window_done = threading.Event()


def _plan_json(conn, plan_id: int, p) -> dict:
    row = conn.execute("SELECT created_at, status FROM plan WHERE id=?", (plan_id,)).fetchone()
    urls = {r["id"]: r["url"] for r in conn.execute("SELECT id, url FROM recipe")}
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
            "price": sp["price"] if sp else None, "cost": l.cost,
            "leftover": service.amount(l.leftover, l.base_unit) if l.leftover > 1e-6 else "",
            "waste": round(l.waste_frac, 2), "used_by": l.used_by, "note": l.note})
    return {
        "id": plan_id, "created_at": row["created_at"], "status": row["status"],
        "score": round(p.score, 2), "cost": round(p.cost, 2), "waste": round(p.waste, 2),
        "recipes": [{"id": r.id, "title": r.title, "minutes": r.minutes, "tags": r.tags,
                     "url": urls.get(r.id)} for r in p.recipes],
        "lines": lines,
        "unmatched": sum(1 for l in lines if l["buy"] and not l["product"]),
        "not_buying": [{"item": l["item"], "why": f"covered by {covered[l['item']]}"
                        if l["item"] in covered else "in your pantry"}
                       for l in lines if not l["buy"]],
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
    return HTMLResponse(resources.files("mealagent").joinpath("ui/index.html").read_text("utf-8"))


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
    rows = conn.execute(
        """SELECT r.id, r.title, r.url, r.total_minutes, r.tags, r.saved,
                  (SELECT rating FROM cook_log c WHERE c.recipe_id = r.id AND rating IS NOT NULL
                   ORDER BY logged_at DESC LIMIT 1) AS rating,
                  (SELECT MAX(logged_at) FROM cook_log c WHERE c.recipe_id = r.id AND cooked = 1)
                   AS last_cooked,
                  (SELECT COUNT(*) FROM recipe_ingredient i WHERE i.recipe_id = r.id) AS n_ingredients
           FROM recipe r ORDER BY r.title""").fetchall()
    return JSONResponse([{
        "id": r["id"], "title": r["title"], "url": r["url"], "minutes": r["total_minutes"],
        "tags": json.loads(r["tags"] or "[]"), "saved": bool(r["saved"]), "rating": r["rating"],
        "last_cooked": r["last_cooked"], "ingredients": r["n_ingredients"],
        "preference": round(prefs.get(r["id"], 0), 2)} for r in rows])


async def cooked(request: Request) -> Response:
    b = await _body(request)
    rating = b.get("rating")
    if rating is not None and rating not in (1, 2, 3, 4, 5):
        return _error(400, "rating must be 1 to 5")
    learn.log_cooked(db.connect(), request.path_params["recipe_id"], b.get("plan_id"),
                     not b.get("skipped", False), rating, b.get("again"))
    return JSONResponse({"ok": True})


def _run_job(job: dict, plan_id: int | None) -> None:
    from .sources import heb
    conn = db.connect()
    try:
        missing = service.lines_to_match(conn, plan_id)
        job["total"] = len(missing)

        def progress(item, pick, error):
            job["items"].append({"item": item, "product": pick["name"] if pick else None,
                                 "price": pick["price"] if pick else None, "error": error})

        service.match(conn, missing, progress)
    except heb.AuthRequired:
        job["error"], job["sign_in"] = SIGN_IN_HINT, True
    except Exception as e:
        job["error"] = f"{type(e).__name__}: {e}"
    finally:
        job["done"] = True


async def start_match(request: Request) -> Response:
    b = await _body(request)
    plan_id = None if b.get("all") else request.path_params["plan_id"]
    with _job_lock:
        if any(not j["done"] for j in JOBS.values()):
            return _error(409, "a product search is already running")
        job = {"id": uuid.uuid4().hex, "items": [], "total": None, "done": False, "error": None,
               "sign_in": False}
        JOBS[job["id"]] = job
    threading.Thread(target=_run_job, args=(job, plan_id), daemon=True).start()
    return JSONResponse(job)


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
    from .sources import heb_session
    return JSONResponse({**heb_session.status(), "window": WINDOW["state"], "kind": WINDOW["kind"],
                         "error": WINDOW["error"], "found": WINDOW["found"]})


def _run_window(kind: str, url: str | None) -> None:
    """Hold an HEB window open in your browser until you press done or cancel on the
    page (or 15 minutes pass): to sign in, or to record HEB's current query ids."""
    from .sources import heb_session
    try:
        if kind == "login":
            heb_session.login(lambda: _window_done.wait(timeout=900) and not WINDOW["cancel"])
        else:
            found = heb_session.capture_queries(
                url, lambda: (None if not _window_done.is_set() else not WINDOW["cancel"]))
            WINDOW["found"] = sorted(found)
        WINDOW["error"] = None
    except Exception as e:
        WINDOW["error"] = f"{type(e).__name__}: {e}"
    finally:
        WINDOW["state"] = "idle"


def _open_window(kind: str, url: str | None = None) -> Response:
    if WINDOW["state"] != "idle":
        return _error(409, "an HEB window is already open")
    WINDOW.update(state="waiting", kind=kind, error=None, cancel=False, found=[])
    _window_done.clear()
    threading.Thread(target=_run_window, args=(kind, url), daemon=True).start()
    return JSONResponse({"window": "waiting", "kind": kind})


async def heb_login(request: Request) -> Response:
    """Open your browser on HEB's sign-in page, the same window `mealagent login heb` uses."""
    return _open_window("login")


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
        return _error(409, "no HEB window is open")
    WINDOW["state"] = "saving"
    _window_done.set()
    for _ in range(60):                                  # saving takes a few seconds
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


def create_app(port: int):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def guard(scope, receive, send, app):
        request = Request(scope)
        if request.headers.get("host") not in hosts:
            return await _error(403, "unknown host")(scope, receive, send)
        if request.method != "GET":
            origin = request.headers.get("origin")
            if origin and origin.split("://", 1)[-1] not in hosts:
                return await _error(403, "requests from other sites are refused")(scope, receive, send)
            if not request.headers.get("content-type", "").startswith("application/json"):
                return await _error(415, "send JSON")(scope, receive, send)
        return await app(scope, receive, send)

    inner = Starlette(exception_handlers={Exception: _unexpected}, routes=[
        Route("/", index),
        Route("/api/plans/latest", latest),
        Route("/api/plans", new_plan, methods=["POST"]),
        Route("/api/plans/{plan_id:int}", get_plan),
        Route("/api/plans/{plan_id:int}/match", start_match, methods=["POST"]),
        Route("/api/plans/{plan_id:int}/cart", cart_preview),
        Route("/api/plans/{plan_id:int}/cart", add_to_cart, methods=["POST"]),
        Route("/api/plans/{plan_id:int}/review", review, methods=["POST"]),
        Route("/api/jobs/{job_id}", get_job),
        Route("/api/heb", heb_status),
        Route("/api/heb/login", heb_login, methods=["POST"]),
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
        Route("/api/recipes/{recipe_id}/cooked", cooked, methods=["POST"]),
    ])

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        return await guard(scope, receive, send, inner)

    return app
