import pytest
from starlette.testclient import TestClient

from mealagent import db, service, web


@pytest.fixture
def conn(monkeypatch, tmp_path):
    # A file, opened per request like the real server does (requests run on worker threads).
    real_connect, path = db.connect, tmp_path / "test.db"
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(path))
    conn = db.connect()
    for rid, title, item in (("1", "Tacos", "cilantro"), ("2", "Salsa", "cilantro"),
                             ("3", "Toast", "bread"), ("4", "Soup", "leek")):
        db.upsert_recipe(conn, {"id": rid, "title": title, "url": f"https://x/{rid}"}, saved=True)
        db.set_ingredients(conn, rid, [{"raw": f"1 bunch {item}", "item": item, "qty": 0.5,
                                        "unit": "bunch"}])
    conn.execute("""INSERT INTO sku_pref (item, product_id, name, pkg_qty, pkg_unit, price)
                    VALUES ('cilantro', '42', 'H-E-B Cilantro', 1, 'bunch', 0.6)""")
    conn.commit()
    return conn


@pytest.fixture
def client(conn):
    return TestClient(web.create_app(8765), base_url="http://127.0.0.1:8765")


def test_page_and_empty_state(client):
    assert "Meal planner" in client.get("/").text
    assert client.get("/api/plans/latest").json() is None


def test_plan_shares_ingredients_and_swaps(client):
    p = client.post("/api/plans", json={"k": 2}).json()
    assert {r["title"] for r in p["recipes"]} == {"Tacos", "Salsa"}       # one bunch for both
    cilantro = next(l for l in p["lines"] if l["item"] == "cilantro")
    assert cilantro["buy"] == 1 and cilantro["product"] == "H-E-B Cilantro"
    assert client.get("/api/plans/latest").json()["id"] == p["id"]

    swapped = client.post("/api/plans", json={"k": 2, "include": ["1"], "exclude": ["2"]}).json()
    ids = {r["id"] for r in swapped["recipes"]}
    assert "1" in ids and "2" not in ids and swapped["unmatched"] == 1


def test_cart_needs_confirm_and_only_adds_matched(client, monkeypatch):
    added = []
    monkeypatch.setattr(service, "add_to_cart",
                        lambda conn, pid, p: added.append(pid) or {"added": ["cilantro"], "failed": []})
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()
    preview = client.get(f"/api/plans/{p['id']}/cart").json()
    assert [a["product"] for a in preview["adds"]] == ["H-E-B Cilantro"]
    assert preview["skipped"] == ["bread"]
    assert client.post(f"/api/plans/{p['id']}/cart", json={}).status_code == 400
    assert added == []
    assert client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True}).json() == {
        "added": 1, "failed": [], "repair": False}


def test_rate_replaces_your_rating(client, conn):
    assert client.post("/api/recipes/1/rate", json={"rating": 6}).status_code == 400
    assert client.post("/api/recipes/1/rate", json={}).status_code == 400
    assert client.post("/api/recipes/nope/rate", json={"rating": 4}).status_code == 404
    assert client.post("/api/recipes/1/rate", json={"rating": 2}).json() == {"ok": True}
    client.post("/api/recipes/1/rate", json={"rating": 5, "again": True})
    tacos = next(r for r in client.get("/api/recipes").json() if r["id"] == "1")
    assert tacos["rating"] == 5 and tacos["again"] is True and tacos["last_cooked"] is None
    assert conn.execute("SELECT COUNT(*) FROM rating").fetchone()[0] == 1


def test_refuses_other_sites_and_hosts(client):
    assert client.post("/api/plans", json={"k": 2},
                       headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/plans", content="k=2",
                       headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 415
    assert client.get("/api/recipes", headers={"Host": "evil.example"}).status_code == 403
    assert client.post("/api/plans", json={"k": 2},
                       headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200


def test_amounts_read_like_a_recipe():
    assert service.amount(453.592, "g") == "1 lb"
    assert service.amount(56.7, "g") == "2 oz"
    assert service.amount(236.588, "ml") == "1 cup"
    assert service.amount(14.7868, "ml") == "1 tbsp"
    assert service.amount(3, "clove") == "3 cloves"
    assert service.amount(2, "ea") == "2"
    assert service.amount(1, "can") == "1 can" and service.amount(0.5, "bunch") == "0.5 bunches"


@pytest.mark.parametrize("finish,saved", [("done", True), ("cancel", False)])
def test_heb_sign_in_from_the_page(client, monkeypatch, finish, saved):
    import threading

    from mealagent.sources import heb, heb_session, nyt_session
    answered = threading.Event()
    result = {}

    def fake_login(wait_for_user):                       # stands in for the real browser window
        result["saved"] = wait_for_user()
        answered.set()
        return {}

    monkeypatch.setattr(heb_session, "login", fake_login)
    monkeypatch.setattr(heb_session, "status", lambda: {"signed_in": result.get("saved", False)})
    assert client.get("/api/heb").json()["signed_in"] is False
    assert client.post("/api/heb/login", json={}).json() == {"window": "waiting", "kind": "login"}
    assert client.post("/api/heb/login", json={}).status_code == 409      # one window at a time
    client.post(f"/api/heb/window/{finish}", json={})
    assert answered.wait(5) and result["saved"] is saved
    for _ in range(50):                                  # the sign-in thread finishes
        if client.get("/api/heb").json()["window"] == "idle":
            break
        threading.Event().wait(0.05)
    assert client.get("/api/heb").json() == {"signed_in": saved, "window": "idle", "kind": "login",
                                             "error": None, "found": [], "screen": False,
                                             "nyt_signed_in": nyt_session.signed_in(),
                                             "store": heb.store()}


def test_sign_in_message_on_page_not_cli_hint(client, monkeypatch):
    from mealagent.sources import heb

    def needs_login(*a):
        raise heb.AuthRequired("HEB search needs you signed in: run `mealagent login heb`")

    monkeypatch.setattr(service, "add_to_cart", needs_login)
    p = client.post("/api/plans", json={"k": 2}).json()
    r = client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True})
    assert r.status_code == 401 and "mealagent" not in r.json()["error"]


def test_heb_failure_is_a_message_not_a_crash(client, monkeypatch):
    from mealagent.sources import heb

    def rotated(*a):
        raise heb.ToolError("cart_add_many failed: Error calling tool 'cart_add_many': "
                           "Persisted query hash for 'cartEstimated' is no longer valid")

    monkeypatch.setattr(service, "add_to_cart", rotated)
    p = client.post("/api/plans", json={"k": 2}).json()
    r = client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True})
    assert r.status_code == 502 and "Nothing was added" in r.json()["error"] and r.json()["repair"]


def test_fix_heb_connection_records_query_ids(client, monkeypatch):
    import threading

    from mealagent.sources import heb_session
    opened = {}

    def fake_capture(url, answer):                       # stands in for the HEB window
        opened["url"] = url
        while answer() is None:
            threading.Event().wait(0.02)
        return {"cartItemV2": "new-id", "cartEstimated": "other-id"}

    monkeypatch.setattr(heb_session, "capture_queries", fake_capture)
    monkeypatch.setattr(heb_session, "status", lambda: {"signed_in": True})
    p = client.post("/api/plans", json={"k": 2}).json()
    r = client.post("/api/heb/repair", json={"plan_id": p["id"]}).json()
    assert r["item"] == "H-E-B Cilantro"
    h = client.post("/api/heb/window/done", json={}).json()
    assert opened["url"].endswith("q=H-E-B+Cilantro")
    assert h["found"] == ["cartEstimated", "cartItemV2"] and h["window"] == "idle"


def test_query_ids_from_heb_requests():
    from mealagent.sources import heb_session
    body = ('[{"operationName": "cartItemV2", "variables": {}, '
            '"extensions": {"persistedQuery": {"version": 1, "sha256Hash": "abc"}}}]')
    assert heb_session._query_ids(body, "https://www.heb.com/graphql") == {"cartItemV2": "abc"}
    url = ('https://www.heb.com/graphql?operationName=cartEstimated&extensions='
           '%7B%22persistedQuery%22%3A%7B%22sha256Hash%22%3A%22def%22%7D%7D')
    assert heb_session._query_ids(None, url) == {"cartEstimated": "def"}


def test_saved_query_ids_round_trip(tmp_path, monkeypatch):
    from mealagent.sources import heb_session
    monkeypatch.setattr(heb_session, "QUERIES_PATH", tmp_path / "q.json")
    heb_session.remember_queries({"cartEstimated": "a"})
    heb_session.remember_queries({"cartItemV2": "b"})
    assert heb_session.saved_queries() == {"cartEstimated": "a", "cartItemV2": "b"}


def test_cart_add_runs_for_real_on_a_worker_thread(client, conn, monkeypatch):
    from mealagent.sources import heb
    sent = []

    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(heb, "server", lambda: Srv())
    monkeypatch.setattr(heb, "cart_add_many", lambda s, items: sent.append(items) or {
        "added": [i["product_id"] for i in items], "failed": []})
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "2"]}).json()
    r = client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True})
    assert r.json() == {"added": 1, "failed": [], "repair": False}
    assert sent == [[{"product_id": "42", "sku_id": None, "quantity": 1}]]
    assert conn.execute("SELECT status FROM plan WHERE id=?", (p["id"],)).fetchone()[0] == "carted"


def test_other_errors_are_not_blamed_on_heb(conn, monkeypatch):
    monkeypatch.setattr(service, "add_to_cart", lambda *a: 1 / 0)
    client = TestClient(web.create_app(8765), base_url="http://127.0.0.1:8765",
                        raise_server_exceptions=False)   # see the response the page gets
    p = client.post("/api/plans", json={"k": 2}).json()
    r = client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True})
    assert r.status_code == 500 and "HEB" not in r.json()["error"]


def test_nothing_added_offers_the_fix(client, conn, monkeypatch):
    from mealagent.sources import heb

    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(heb, "server", lambda: Srv())
    monkeypatch.setattr(heb, "cart_add_many", lambda s, items: {"added": [], "failed": [
        {"product_id": i["product_id"],
         "error": "Persisted query hash for 'cartItemV2' is no longer valid"} for i in items]})
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "2"]}).json()
    r = client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True})
    assert r.status_code == 502 and r.json()["repair"] is True
    assert conn.execute("SELECT COUNT(*) FROM cart_event").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM plan WHERE id=?", (p["id"],)).fetchone()[0] == "draft"


def test_pantry_takes_items_off_the_list(client):
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()
    assert {l["item"] for l in p["lines"] if l["buy"]} == {"cilantro", "bread"}

    # "Enough" (no amount) covers the whole need; an amount covers part of it.
    d = client.post("/api/pantry", json={"item": "Bread", "qty": None}).json()
    assert d["items"][0]["item"] == "bread" and d["items"][0]["amount"] == "enough"
    client.post("/api/pantry", json={"item": "cilantro", "qty": 0.25, "unit": "bunch"})
    p = client.get(f"/api/plans/{p['id']}").json()
    lines = {l["item"]: l for l in p["lines"]}
    assert lines["bread"]["buy"] == 0 and lines["cilantro"]["on_hand"] == "0.25 bunches"

    client.post("/api/pantry/remove", json={"item": "bread"})
    p = client.get(f"/api/plans/{p['id']}").json()
    assert next(l for l in p["lines"] if l["item"] == "bread")["buy"] == 1
    assert client.post("/api/pantry", json={"item": "x", "qty": -1}).status_code == 400
    assert client.post("/api/pantry", json={"item": "", "qty": 1}).status_code == 400


def test_staples_and_running_out(client):
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()
    d = client.post("/api/staples", json={"item": "bread", "staple": True}).json()
    assert d["staples"] == ["bread"]
    p = client.get(f"/api/plans/{p['id']}").json()
    assert "bread" not in {l["item"] for l in p["lines"]}
    client.post("/api/pantry", json={"item": "bread", "qty": 0})          # out: buy it anyway
    p = client.get(f"/api/plans/{p['id']}").json()
    assert next(l for l in p["lines"] if l["item"] == "bread")["buy"] == 1
    assert client.post("/api/staples", json={"item": "bread", "staple": False}).json()["staples"] == []


def test_change_a_product(client, monkeypatch):
    found = [{"product_id": "77", "sku_id": "s77", "name": "Organic Cilantro, 1 bunch", "price": 1.25,
              "pkg_qty": 1.0, "pkg_unit": "bunch"}]
    monkeypatch.setattr(service, "search_products", lambda q: found if q == "cilantro" else [])
    assert client.get("/api/products?q=cilantro").json() == found
    assert client.get("/api/products?q=").json() == []
    p = client.post("/api/plans", json={"k": 2}).json()
    assert client.post("/api/products/pin", json={"item": "cilantro", "product": found[0]}).json() == {"ok": True}
    line = next(l for l in client.get(f"/api/plans/{p['id']}").json()["lines"] if l["item"] == "cilantro")
    assert line["product"] == "Organic Cilantro, 1 bunch" and line["cost"] == 1.25
    assert client.post("/api/products/pin", json={"item": "cilantro", "product": {}}).status_code == 400


def test_substitute_covers_an_ingredient(client, conn):
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "4"]}).json()     # cilantro, leek

    def buying():
        return {l["item"] for l in client.get(f"/api/plans/{p['id']}").json()["lines"] if l["buy"]}

    assert buying() == {"cilantro", "leek"}
    d = client.post("/api/pantry", json={"item": "Cilantro Paste", "covers": ["Cilantro"]}).json()
    assert d["items"][0]["covers"] == ["cilantro"]
    assert buying() == {"leek"}
    plan = client.get(f"/api/plans/{p['id']}").json()
    assert plan["not_buying"] == [{"item": "cilantro", "why": "covered by cilantro paste"}]

    client.post("/api/pantry", json={"item": "cilantro paste", "qty": 0})            # ran out
    assert buying() == {"cilantro", "leek"}
    client.post("/api/pantry", json={"item": "cilantro paste", "expires_on": "2000-01-01"})
    assert buying() == {"cilantro", "leek"}                                          # expired

    # Used up and removed, then added again: it remembers what it covers.
    client.post("/api/pantry/remove", json={"item": "cilantro paste"})
    d = client.post("/api/pantry", json={"item": "cilantro paste"}).json()
    assert d["items"][0]["covers"] == ["cilantro"] and buying() == {"leek"}
    d = client.post("/api/pantry", json={"item": "cilantro paste", "covers": []}).json()
    assert d["items"][0]["covers"] == [] and buying() == {"cilantro", "leek"}
    assert client.post("/api/pantry", json={"item": "x", "covers": "cilantro"}).status_code == 400


def test_substitute_suggestions(client, conn):
    db.set_ingredients(conn, "4", [{"raw": "2 cups low-sodium chicken broth", "item": "low-sodium chicken broth",
                                    "qty": 2, "unit": "cup"}])
    conn.commit()
    s = client.get("/api/substitutes?item=Better Than Bouillon Roasted Chicken Base").json()["suggested"]
    assert s[0] == "low-sodium chicken broth" and "chicken stock" in s and "beef broth" not in s
    assert client.get("/api/substitutes?item=chicken stock").json()["suggested"][-1] == "chicken broth"
    assert client.get("/api/substitutes?item=lemon").json()["suggested"] == ["lemon juice", "lemon zest"]
    assert client.get("/api/substitutes?item=").json()["suggested"] == []


def test_package_size_in_recipe_units(client, conn):
    db.set_ingredients(conn, "4", [{"raw": "10 garlic cloves", "item": "garlic", "qty": 10, "unit": "clove"}])
    conn.execute("""INSERT INTO sku_pref (item, product_id, name, pkg_qty, pkg_unit, price)
                    VALUES ('garlic', '9', 'Fresh Garlic', 1, 'ea', 0.5)""")
    conn.commit()
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "4"]}).json()
    garlic = next(l for l in p["lines"] if l["item"] == "garlic")
    assert garlic["size_unknown"] and garlic["buy"] == 1 and garlic["recipe_unit"] == "clove"

    # One bulb holds about 5 cloves: 10 cloves is 2 bulbs.
    assert client.post("/api/products/size", json={"item": "garlic", "pkg_qty": 5,
                                                   "pkg_unit": "cloves"}).json() == {"ok": True}
    garlic = next(l for l in client.get(f"/api/plans/{p['id']}").json()["lines"] if l["item"] == "garlic")
    assert garlic["buy"] == 2 and garlic["cost"] == 1.0 and not garlic["size_unknown"]
    assert client.post("/api/products/size", json={"item": "garlic", "pkg_qty": 0, "pkg_unit": "clove"}).status_code == 400


def test_buy_count_for_one_plan(client, conn):
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "2"]}).json()     # 1 bunch cilantro
    p2 = client.post(f"/api/plans/{p['id']}/buy", json={"item": "cilantro", "packages": 3}).json()
    line = next(l for l in p2["lines"] if l["item"] == "cilantro")
    assert line["buy"] == 3 and line["your_count"] and line["cost"] == pytest.approx(1.8)
    assert line["leftover"] == "2 bunches" and line["waste"] == 2.0
    p2 = client.post(f"/api/plans/{p['id']}/buy", json={"item": "cilantro", "packages": 0}).json()
    assert p2["not_buying"] == [{"item": "cilantro", "why": "you set 0"}]
    p2 = client.post(f"/api/plans/{p['id']}/buy", json={"item": "cilantro", "packages": None}).json()
    assert next(l for l in p2["lines"] if l["item"] == "cilantro")["buy"] == 1
    assert client.post(f"/api/plans/{p['id']}/buy", json={"item": "cilantro", "packages": 1.5}).status_code == 400
    client.post(f"/api/plans/{p['id']}/buy", json={"item": "cilantro", "packages": 3})
    other = client.post("/api/plans", json={"k": 2, "include": ["1", "2"]}).json()   # a new draft
    assert next(l for l in other["lines"] if l["item"] == "cilantro")["buy"] == 1
    assert client.post(f"/api/plans/{p['id']}/buy", json={"item": "cilantro", "packages": 1}).status_code == 404


def _wait(client, job):
    import time
    for _ in range(100):
        if job["done"]:
            return job
        time.sleep(0.05)
        job = client.get(f"/api/jobs/{job['id']}").json()
    raise AssertionError("job didn't finish")


def test_add_recipe_from_a_link(client, conn, monkeypatch):
    from mealagent import normalize
    from mealagent.sources import nyt, web_recipe
    monkeypatch.setattr(normalize, "_parse_with_llm",
                        lambda lines: [normalize.parse_line_fallback(l) for l in lines])
    monkeypatch.setattr(web_recipe, "fetch", lambda url: {
        "id": "web-abc", "title": "Lentil Soup", "url": url, "servings": 4, "total_minutes": 40,
        "tags": ["soup"], "ingredient_lines": ["1 onion", "2 cups red lentils"]})
    job = _wait(client, client.post("/api/recipes/import", json={"url": "https://example.com/soup"}).json())
    assert job["error"] is None and job["items"][0]["item"] == "Lentil Soup"
    soup = next(r for r in client.get("/api/recipes").json() if r["id"] == "web-abc")
    assert soup["ingredients"] == 2 and soup["url"] == "https://example.com/soup"

    # NYT links go through the NYT server (your subscription), not a page fetch.
    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(nyt, "server", lambda: Srv())
    monkeypatch.setattr(nyt, "get", lambda s, rid: {"id": rid, "title": "NYT Soup", "url": None,
                                                    "tags": [], "ingredient_lines": ["1 leek"]})
    job = _wait(client, client.post("/api/recipes/import", json={
        "url": "https://cooking.nytimes.com/recipes/1024503-marry-me-chicken"}).json())
    assert job["items"][0]["item"] == "NYT Soup"
    assert any(r["id"] == "1024503" for r in client.get("/api/recipes").json())

    def not_a_recipe(url):
        raise web_recipe.NotARecipe("That page doesn't include a recipe the planner can read.")

    monkeypatch.setattr(web_recipe, "fetch", not_a_recipe)
    job = _wait(client, client.post("/api/recipes/import", json={"url": "https://example.com/blog"}).json())
    assert job["error"].startswith("That page doesn't include")
    assert client.post("/api/recipes/import", json={"url": ""}).status_code == 400


def test_sync_nyt_from_the_page(client, monkeypatch):
    from mealagent.sources.mcp_client import AuthRequired

    def fake_sync(conn, on_start, on_recipe, **kw):
        on_start(5, 2)
        on_recipe("Chicken Paprikash", 12)
        on_recipe("Overnight Oats", 7)

    monkeypatch.setattr(service, "sync_nyt", fake_sync)
    job = _wait(client, client.post("/api/recipes/sync", json={}).json())
    assert job["kind"] == "NYT sync" and job["total"] == 2 and job["saved"] == 5
    assert [i["item"] for i in job["items"]] == ["Chicken Paprikash", "Overnight Oats"]

    def signed_out(conn, on_start, on_recipe, **kw):
        raise AuthRequired("login required")

    monkeypatch.setattr(service, "sync_nyt", signed_out)
    job = _wait(client, client.post("/api/recipes/sync", json={}).json())
    assert "NYT" in job["error"] and job["sign_in"] == "nyt"


def test_remove_and_restore_a_recipe(client, conn):
    p = client.post("/api/plans", json={"k": 2}).json()
    conn.execute("UPDATE plan SET status='carted' WHERE id=?", (p["id"],))   # ordered, so it's kept
    conn.commit()
    assert {r["id"] for r in p["recipes"]} == {"1", "2"}
    assert client.post("/api/recipes/1/remove", json={}).json() == {"ok": True}
    assert "1" not in {r["id"] for r in client.get("/api/recipes").json()}
    assert [r["id"] for r in client.get("/api/recipes?removed=1").json()] == ["1"]
    assert "1" not in {r["id"] for r in client.post("/api/plans", json={"k": 2}).json()["recipes"]}
    assert {r["id"] for r in client.get(f"/api/plans/{p['id']}").json()["recipes"]} == {"1", "2"}  # old plan intact
    client.post("/api/recipes/1/remove", json={"removed": False})
    assert "1" in {r["id"] for r in client.get("/api/recipes").json()}
    assert client.post("/api/recipes/nope/remove", json={}).status_code == 404


def test_sync_hides_recipes_unsaved_on_nyt(client, conn, monkeypatch):
    from mealagent.sources import nyt, web_recipe

    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    box = {"items": [{"id": "1"}, {"id": "2"}, {"id": "3"}], "complete": True}
    monkeypatch.setattr(nyt, "server", lambda: Srv())
    monkeypatch.setattr(nyt, "list_all_saved", lambda s, pages: (box["items"], box["complete"]))
    from mealagent import normalize
    monkeypatch.setattr(normalize, "_parse_with_llm",
                        lambda lines: [normalize.parse_line_fallback(l) for l in lines])
    monkeypatch.setattr(nyt, "get", lambda s, rid: {
        "id": rid, "title": f"Recipe {rid}", "url": f"https://nyt/{rid}", "tags": [],
        "ingredient_lines": ["1 bunch cilantro"], "author": "A. Cook", "rating": 4.5, "rating_count": 10})
    monkeypatch.setattr(web_recipe, "page_image", lambda url, use_browser=False: f"https://img/{url[-1]}.jpg")
    client.post("/api/recipes/3/remove", json={})                   # removed here: stays removed

    service.sync_nyt(conn)                                          # 4 isn't saved on NYT any more
    lib = {r["id"]: r for r in client.get("/api/recipes").json()}
    assert set(lib) == {"1", "2"}
    assert lib["1"]["image"] == "https://img/1.jpg" and lib["1"]["author"] == "A. Cook"
    assert lib["1"]["site_rating"] == 4.5

    box["items"].append({"id": "4"})                                # saved again on NYT
    service.sync_nyt(conn)
    assert set(r["id"] for r in client.get("/api/recipes").json()) == {"1", "2", "4"}

    box["items"], box["complete"] = [{"id": "1"}], False            # a partial list hides nothing
    service.sync_nyt(conn)
    assert set(r["id"] for r in client.get("/api/recipes").json()) == {"1", "2", "4"}


def test_heb_links(client, monkeypatch):
    from mealagent.sources import heb
    assert heb.product_url("325168", "Fresh Garlic") == "https://www.heb.com/product-detail/fresh-garlic/325168"
    assert heb.product_url("1", None).endswith("/product/1")
    p = client.post("/api/plans", json={"k": 2}).json()
    cilantro = next(l for l in p["lines"] if l["item"] == "cilantro")
    assert cilantro["product_url"] == "https://www.heb.com/product-detail/h-e-b-cilantro/42"



def _order(client, conn, monkeypatch, plan_id):
    from mealagent.sources import heb

    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(heb, "server", lambda: Srv())
    monkeypatch.setattr(heb, "cart_add_many", lambda s, items: {
        "added": [i["product_id"] for i in items], "failed": []})
    return client.post(f"/api/plans/{plan_id}/cart", json={"confirm": True}).json()


def test_plans_are_drafts_until_ordered(client, conn, monkeypatch):
    first = client.post("/api/plans", json={"k": 2}).json()
    assert first["status"] == "draft"
    second = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()
    assert conn.execute("SELECT COUNT(*) FROM plan").fetchone()[0] == 1          # the draft was replaced
    assert client.get(f"/api/plans/{first['id']}").status_code == 404
    assert client.get("/api/plans/history").json() == []

    assert _order(client, conn, monkeypatch, second["id"])["added"] == 1
    hist = client.get("/api/plans/history").json()
    assert [h["id"] for h in hist] == [second["id"]] and hist[0]["cost"] == 0.6
    assert {r["title"] for r in hist[0]["recipes"]} == {r["title"] for r in second["recipes"]}
    assert client.get(f"/api/plans/{second['id']}").json()["status"] == "ordered"

    # A new draft doesn't touch the ordered plan, and is what the page shows.
    third = client.post("/api/plans", json={"k": 2}).json()
    assert client.get("/api/plans/latest").json()["id"] == third["id"]
    assert [h["id"] for h in client.get("/api/plans/history").json()] == [second["id"]]


def test_cooked_dates_come_from_ordered_plans(client, conn, monkeypatch):
    from mealagent import learn
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "2"]}).json()
    before = learn.recipe_preferences(conn)
    assert learn.last_cooked(conn) == {}                                         # a draft isn't cooking
    _order(client, conn, monkeypatch, p["id"])
    assert set(learn.last_cooked(conn)) == {"1", "2"}
    after = learn.recipe_preferences(conn)
    assert after["1"] < before["1"] and after["3"] == before["3"]               # rest for 3 weeks
    tacos = next(r for r in client.get("/api/recipes").json() if r["id"] == "1")
    assert tacos["last_cooked"]


def test_add_a_pasted_recipe(client, conn, monkeypatch):
    from mealagent import normalize
    monkeypatch.setattr(normalize, "_parse_with_llm",
                        lambda lines: [normalize.parse_line_fallback(l) for l in lines])
    r = client.post("/api/recipes/read-text", json={
        "text": "Lentil Soup\nTotal time: 40 minutes\nIngredients\n- 1 onion\n- 2 cups red lentils\nSteps\nCook."}).json()
    assert r == {"title": "Lentil Soup", "ingredients": ["1 onion", "2 cups red lentils"],
                 "minutes": 40, "servings": None}
    assert client.post("/api/recipes/read-text", json={"text": ""}).status_code == 400

    job = _wait(client, client.post("/api/recipes/import-text", json={
        "title": "Lentil Soup", "minutes": 40, "ingredients": ["1 onion", "2 cups red lentils", "1 lemon", ""]}).json())
    assert job["error"] is None and job["items"][0]["detail"] == "3 ingredients"
    soup = next(x for x in client.get("/api/recipes").json() if x["title"] == "Lentil Soup")
    assert soup["minutes"] == 40 and soup["ingredients"] == 3 and soup["source"] == "web"
    assert client.post("/api/recipes/import-text", json={"title": "X", "ingredients": [" "]}).status_code == 400
    assert client.post("/api/recipes/import-text", json={"title": "X", "ingredients": "1 egg"}).status_code == 400


def test_clear_history(client, conn, monkeypatch):
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "2"]}).json()
    _order(client, conn, monkeypatch, p["id"])
    client.post("/api/recipes/1/rate", json={"rating": 4})
    draft = client.post("/api/plans", json={"k": 2}).json()
    assert len(client.get("/api/plans/history").json()) == 1

    assert client.post("/api/plans/history/clear", json={}).status_code == 400   # must confirm
    assert client.post("/api/plans/history/clear", json={"confirm": True}).json() == {"removed": 1}
    assert client.get("/api/plans/history").json() == []
    assert client.get("/api/plans/latest").json()["id"] == draft["id"]          # the draft stays
    assert conn.execute("SELECT COUNT(*) FROM cart_event").fetchone()[0] == 0
    tacos = next(r for r in client.get("/api/recipes").json() if r["id"] == "1")
    assert tacos["last_cooked"] is None and tacos["rating"] == 4                # ratings kept by default

    client.post("/api/plans/history/clear", json={"confirm": True, "ratings": True})
    assert conn.execute("SELECT COUNT(*) FROM rating").fetchone()[0] == 0


def test_app_icon(client):
    png = client.get("/icon.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert png.content.startswith(b"\x89PNG")
    ico = client.get("/favicon.ico")
    assert ico.headers["content-type"] == "image/x-icon" and ico.content[:4] == b"\x00\x00\x01\x00"
    assert 'rel="icon"' in client.get("/").text


def test_add_plan_to_an_heb_list(client, conn, monkeypatch):
    from mealagent import learn
    from mealagent.sources import heb_lists
    made = []
    monkeypatch.setattr(heb_lists, "make", lambda name, items, store: made.append((name, items)) or {
        "id": "L1", "name": name, "items": len(items), "replaced": False})
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()   # cilantro has a product, bread doesn't
    preview = client.get(f"/api/plans/{p['id']}/list").json()
    assert preview["name"].startswith("Week of ")
    assert [(i["item"], i["product_id"]) for i in preview["items"]] == [("bread", None), ("cilantro", "42")]
    assert client.post(f"/api/plans/{p['id']}/list", json={}).status_code == 400 and not made

    r = client.post(f"/api/plans/{p['id']}/list", json={"confirm": True}).json()
    assert r["items"] == 2 and made[0][1][1] == {"product_id": "42", "name": "cilantro", "quantity": 1}
    plan = client.get(f"/api/plans/{p['id']}").json()
    assert plan["status"] == "ordered" and plan["ordered_via"] == "list"
    assert [h["id"] for h in client.get("/api/plans/history").json()] == [p["id"]]
    assert set(learn.last_cooked(conn)) == {"1", "3"}

    def broken(*a):
        raise heb_lists.ToolError("createShoppingList failed: nope")

    q = client.post("/api/plans", json={"k": 2}).json()
    monkeypatch.setattr(heb_lists, "make", broken)
    r = client.post(f"/api/plans/{q['id']}/list", json={"confirm": True})
    assert r.status_code == 502 and "Nothing was saved" in r.json()["error"]
    assert client.get(f"/api/plans/{q['id']}").json()["status"] == "draft"


def test_links_open_in_the_default_browser(client, monkeypatch):
    import webbrowser
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    assert client.post("/api/open", json={"url": "https://www.heb.com/cart"}).json() == {"ok": True}
    for bad in ("file:///C:/Windows/notepad.exe", "javascript:alert(1)", "", "https://"):
        assert client.post("/api/open", json={"url": bad}).status_code == 400
    assert client.post("/api/open", json={"url": "https://x.com"},
                       headers={"Origin": "https://evil.example"}).status_code == 403
    assert opened == ["https://www.heb.com/cart"]


def test_sync_fills_in_missing_nyt_photos(conn, monkeypatch):
    """Recipes synced while NYT refused the photo lookup get theirs on the next sync."""
    from contextlib import nullcontext

    from mealagent.sources import nyt
    conn.execute("UPDATE recipe SET rating = 4.5 WHERE id = '1'")          # only its photo is missing
    conn.executemany("INSERT INTO parse_cache (raw, json) VALUES (?, '{}')",
                     [(r[0],) for r in conn.execute("SELECT DISTINCT raw FROM recipe_ingredient").fetchall()])
    conn.commit()
    monkeypatch.setattr(nyt, "server", lambda: nullcontext())
    monkeypatch.setattr(nyt, "list_all_saved", lambda s, pages: ([{"id": i} for i in "1234"], True))
    monkeypatch.setattr(nyt, "get", lambda s, rid: {"image": f"https://static01.nyt.com/{rid}.jpg",
                                                    "author": "A", "rating": 4.6, "rating_count": 9})
    service.sync_nyt(conn)
    assert [r[0] for r in conn.execute("SELECT image FROM recipe ORDER BY id")] == [
        f"https://static01.nyt.com/{i}.jpg" for i in "1234"]


def test_nyt_sign_in_from_the_page(client, monkeypatch):
    import threading

    from mealagent.sources import nyt_session
    monkeypatch.setattr(nyt_session, "signed_in", lambda: False)
    outcome = {}

    def fake_login(wait_for_user):                       # stands in for the real browser window
        if wait_for_user():
            raise nyt_session.NotSignedIn("That window isn't signed in to NYT yet.")
        outcome["cancelled"] = True

    def settle():
        for _ in range(50):
            h = client.get("/api/heb").json()
            if h["window"] == "idle":
                return h
            threading.Event().wait(0.05)

    monkeypatch.setattr(nyt_session, "login", fake_login)
    assert client.post("/api/nyt/login", json={}).json() == {"window": "waiting", "kind": "nyt"}
    assert client.post("/api/heb/login", json={}).status_code == 409       # one window at a time
    h = client.post("/api/heb/window/done", json={}).json()
    assert h["error"] == "That window isn't signed in to NYT yet." and h["nyt_signed_in"] is False
    client.post("/api/nyt/login", json={})
    client.post("/api/heb/window/cancel", json={})
    assert settle()["error"] is None and outcome["cancelled"]


def test_nyt_sign_in_needed_says_nyt_not_heb(client, monkeypatch):
    import time

    from mealagent.sources.mcp_client import AuthRequired

    def refuse(*a, **k):
        raise AuthRequired("login required")

    monkeypatch.setattr(service, "sync_nyt", refuse)
    monkeypatch.setattr(service, "import_recipe", refuse)
    for path, body in (("sync", {}), ("import", {"url": "https://cooking.nytimes.com/recipes/1-x"})):
        job = client.post(f"/api/recipes/{path}", json=body).json()
        for _ in range(50):
            job = client.get(f"/api/jobs/{job['id']}").json()
            if job["done"]:
                break
            time.sleep(0.05)
        assert job["sign_in"] == "nyt" and "NYT" in job["error"]


def test_choose_a_store_in_settings(client, monkeypatch):
    from mealagent.sources import heb, heb_stores
    found = [{"id": "699", "name": "Nogalitos H-E-B", "street": "1601 Nogalitos", "city": "San Antonio, TX",
              "zip": "78204", "miles": 0.8, "url": "https://www.heb.com/heb-store/tx/x/nogalitos-h-e-b-699"}]
    monkeypatch.setattr(heb, "STORE_ID", "55")                             # from .env
    assert client.get("/api/heb").json()["store"] == {"id": "55"}
    monkeypatch.setattr(heb_stores, "search", lambda near: found if near == "78204" else [])
    assert client.get("/api/stores?near=78204").json() == found
    assert client.get("/api/stores?near=").json() == []
    assert client.post("/api/store", json={"id": "evil"}).status_code == 400
    assert client.post("/api/store", json={**found[0], "url": "javascript:alert(1)"}).json().get("url") is None
    client.post("/api/store", json=found[0])
    store = client.get("/api/heb").json()["store"]                         # your choice beats .env
    assert store["id"] == "699" and store["name"] == "Nogalitos H-E-B" and "miles" not in store
    assert heb.store_id() == "699"


def test_store_search_failure_is_plain(client, monkeypatch):
    from mealagent.sources import heb, heb_stores

    def down(near):
        raise heb.ToolError("timed out")

    monkeypatch.setattr(heb_stores, "search", down)
    r = client.get("/api/stores?near=78204")
    assert r.status_code == 502 and "store search" in r.json()["error"]


def test_sign_out_from_settings(client, monkeypatch, tmp_path):
    from mealagent.sources import heb, heb_session, nyt_session
    profile, auth = tmp_path / "heb-browser", tmp_path / "auth.json"
    cookies = profile / "Default" / "Network" / "Cookies"
    cookies.parent.mkdir(parents=True)
    cookies.write_text("x")
    (profile / "Default" / "Preferences").write_text("{}")
    auth.write_text('{"cookies": []}')
    monkeypatch.setattr(heb_session, "PROFILE", profile)
    monkeypatch.setattr(heb_session, "AUTH_PATH", auth)
    monkeypatch.setattr(heb_session, "_close_leftovers", lambda **k: None)
    assert client.post("/api/signout", json={"site": "other"}).status_code == 400
    assert client.post("/api/signout", json={"site": "heb"}).json()["signed_in"] is False
    assert not auth.exists() and not cookies.exists()
    assert (profile / "Default" / "Preferences").exists()
    monkeypatch.setenv("NYT_S_COOKIE", "from-env")                         # can't be removed from here
    r = client.post("/api/signout", json={"site": "nyt"})
    assert r.status_code == 400 and ".env" in r.json()["error"]
    monkeypatch.setitem(web.WINDOW, "state", "waiting")
    assert client.post("/api/signout", json={"site": "heb"}).status_code == 409
