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
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import db, learn, service

JOBS: dict[str, dict] = {}
_job_lock = threading.Lock()
SIGN_IN_HINT = "HEB needs you to sign in."
LOGIN: dict = {"state": "idle", "error": None, "cancel": False}   # state: idle | waiting | saving
_login_done = threading.Event()


def _plan_json(conn, plan_id: int, p) -> dict:
    row = conn.execute("SELECT created_at, status FROM plan WHERE id=?", (plan_id,)).fetchone()
    urls = {r["id"]: r["url"] for r in conn.execute("SELECT id, url FROM recipe")}
    prefs = {r["item"]: r for r in conn.execute("SELECT * FROM sku_pref")}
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
    }


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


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
        added = service.add_to_cart(conn, plan_id, service.load_plan(conn, plan_id))
    except service.NotFound as e:
        return _error(404, str(e))
    except heb.AuthRequired:
        return _error(401, SIGN_IN_HINT)
    return JSONResponse({"added": added})


def review(request: Request) -> Response:
    from .sources import heb
    try:
        out = service.review_cart(db.connect(), request.path_params["plan_id"])
    except heb.AuthRequired:
        return _error(401, SIGN_IN_HINT)
    return JSONResponse([{"item": i, "action": a} for i, a in out])


def heb_status(request: Request) -> Response:
    from .sources import heb_session
    return JSONResponse({**heb_session.status(), "login": LOGIN["state"], "error": LOGIN["error"]})


def _run_login() -> None:
    from .sources import heb_session
    try:
        # Waits for "I'm signed in" on the page, or gives up after 15 minutes.
        heb_session.login(lambda: _login_done.wait(timeout=900) and not LOGIN.get("cancel"))
        LOGIN["error"] = None
    except Exception as e:
        LOGIN["error"] = f"{type(e).__name__}: {e}"
    finally:
        LOGIN["state"] = "idle"


async def heb_login(request: Request) -> Response:
    """Open your browser on HEB's sign-in page, the same window `mealagent login heb` uses."""
    if LOGIN["state"] != "idle":
        return _error(409, "a sign-in window is already open")
    LOGIN.update(state="waiting", error=None, cancel=False)
    _login_done.clear()
    threading.Thread(target=_run_login, daemon=True).start()
    return JSONResponse({"login": "waiting"})


async def heb_login_done(request: Request) -> Response:
    """You've signed in: save the session from that window and close it."""
    if LOGIN["state"] != "waiting":
        return _error(409, "no sign-in window is open")
    LOGIN["state"] = "saving"
    _login_done.set()
    for _ in range(60):                                  # saving takes a few seconds
        if LOGIN["state"] == "idle":
            break
        await asyncio.sleep(0.5)
    return heb_status(request)


async def heb_login_cancel(request: Request) -> Response:
    """Close the sign-in window without saving."""
    if LOGIN["state"] == "waiting":
        LOGIN["cancel"] = True
        _login_done.set()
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

    inner = Starlette(routes=[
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
        Route("/api/heb/login/done", heb_login_done, methods=["POST"]),
        Route("/api/heb/login/cancel", heb_login_cancel, methods=["POST"]),
        Route("/api/recipes", recipes),
        Route("/api/recipes/{recipe_id}/cooked", cooked, methods=["POST"]),
    ])

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        return await guard(scope, receive, send, inner)

    return app
