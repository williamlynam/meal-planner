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


def test_cooked_rating(client, conn):
    assert client.post("/api/recipes/1/cooked", json={"rating": 6}).status_code == 400
    assert client.post("/api/recipes/1/cooked", json={"rating": 5, "again": True}).json() == {"ok": True}
    tacos = next(r for r in client.get("/api/recipes").json() if r["id"] == "1")
    assert tacos["rating"] == 5 and tacos["last_cooked"]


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
    assert service.amount(3, "clove") == "3 clove"
    assert service.amount(2, "ea") == "2"


@pytest.mark.parametrize("finish,saved", [("done", True), ("cancel", False)])
def test_heb_sign_in_from_the_page(client, monkeypatch, finish, saved):
    import threading

    from mealagent.sources import heb_session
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
                                             "error": None, "found": []}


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
    assert conn.execute("SELECT status FROM plan WHERE id=?", (p["id"],)).fetchone()[0] == "proposed"


def test_pantry_takes_items_off_the_list(client):
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()
    assert {l["item"] for l in p["lines"] if l["buy"]} == {"cilantro", "bread"}

    # "Enough" (no amount) covers the whole need; an amount covers part of it.
    d = client.post("/api/pantry", json={"item": "Bread", "qty": None}).json()
    assert d["items"][0]["item"] == "bread" and d["items"][0]["amount"] == "enough"
    client.post("/api/pantry", json={"item": "cilantro", "qty": 0.25, "unit": "bunch"})
    p = client.get(f"/api/plans/{p['id']}").json()
    lines = {l["item"]: l for l in p["lines"]}
    assert lines["bread"]["buy"] == 0 and lines["cilantro"]["on_hand"] == "0.25 bunch"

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
