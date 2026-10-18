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
    monkeypatch.setattr(service, "add_to_cart", lambda conn, pid, p: added.append(pid) or 1)
    p = client.post("/api/plans", json={"k": 2, "include": ["1", "3"]}).json()
    preview = client.get(f"/api/plans/{p['id']}/cart").json()
    assert [a["product"] for a in preview["adds"]] == ["H-E-B Cilantro"]
    assert preview["skipped"] == ["bread"]
    assert client.post(f"/api/plans/{p['id']}/cart", json={}).status_code == 400
    assert added == []
    assert client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True}).json() == {"added": 1}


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
    assert client.post("/api/heb/login", json={}).json() == {"login": "waiting"}
    assert client.post("/api/heb/login", json={}).status_code == 409      # one window at a time
    client.post(f"/api/heb/login/{finish}", json={})
    assert answered.wait(5) and result["saved"] is saved
    for _ in range(50):                                  # the sign-in thread finishes
        if client.get("/api/heb").json()["login"] == "idle":
            break
        threading.Event().wait(0.05)
    assert client.get("/api/heb").json() == {"signed_in": saved, "login": "idle", "error": None}


def test_sign_in_message_on_page_not_cli_hint(client, monkeypatch):
    from mealagent.sources import heb

    def needs_login(*a):
        raise heb.AuthRequired("HEB search needs you signed in: run `mealagent login heb`")

    monkeypatch.setattr(service, "add_to_cart", needs_login)
    p = client.post("/api/plans", json={"k": 2}).json()
    r = client.post(f"/api/plans/{p['id']}/cart", json={"confirm": True})
    assert r.status_code == 401 and "mealagent" not in r.json()["error"]
