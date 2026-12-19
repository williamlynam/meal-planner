"""Adapters against the response shapes the two MCP servers actually return."""
import pytest

from mealagent.sources import heb, nyt
from mealagent.sources.mcp_client import AuthRequired, check


class FakeServer:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def call(self, tool, **args):
        return check(tool, self.call_raw(tool, **args))

    def call_raw(self, tool, **args):
        self.calls.append((tool, args))
        res = self.responses[tool]
        return res(args) if callable(res) else res


# Shape of nyt-cooking-mcp's get_recipe (extract.recipe)
NYT_RECIPE = {
    "id": "1024503", "name": "Marry Me Chicken", "url": "https://cooking.nytimes.com/recipes/1024503",
    "author": "Ali Slagle", "time": {"total": "1 hour 15 minutes", "prep": None, "cook": None},
    "servings": "4 servings", "rating": {"average": 5, "count": 9000}, "description": "",
    "ingredients": ["2 tablespoons olive oil", "1 ½ pounds chicken thighs"], "steps": ["Cook."],
}


def test_nyt_recipe_shape():
    r = nyt.to_recipe(NYT_RECIPE)
    assert r["id"] == "1024503" and r["title"] == "Marry Me Chicken"
    assert r["total_minutes"] == 75 and r["servings"] == 4
    assert r["ingredient_lines"] == NYT_RECIPE["ingredients"]


def test_nyt_saved_stops_at_total():
    box = {"results": [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}], "count": 2, "total": 2}
    s = FakeServer({nyt.T_SAVED: box})
    assert [x["id"] for x in nyt.list_saved(s, pages=5)] == ["1", "2"]
    assert len(s.calls) == 1


def test_nyt_auth_error_is_raised_not_empty():
    s = FakeServer({nyt.T_SAVED: {"error": "auth_required", "message": "No cookie."}})
    with pytest.raises(AuthRequired):
        nyt.list_saved(s)


def test_heb_errors_are_raised():
    with pytest.raises(RuntimeError, match="NO_STORE_SET"):
        check("product_search", {"error": True, "code": "NO_STORE_SET", "message": "x"})
    with pytest.raises(AuthRequired):
        check("cart_get", {"auth_required": True, "message": "Login required"})


def test_heb_cart_add_confirms():
    s = FakeServer({heb.T_CART_ADD_MANY: {"success": True, "added": [{"product_id": "1"}]}})
    res = heb.cart_add_many(s, [{"product_id": "1", "sku_id": "2", "quantity": 1}])
    assert s.calls[0][1]["confirm"] is True and res == {"added": ["1"], "failed": []}


def test_heb_cart_add_reports_each_item():
    # Shape of texas-grocery-mcp's cart_add_many when some items fail.
    s = FakeServer({heb.T_CART_ADD_MANY: {
        "success": False, "error": True, "code": "PARTIAL_FAILURE",
        "message": "1 of 2 item(s) could not be added to cart.",
        "added": [{"product_id": 1, "sku_id": "a", "quantity": 1}],
        "failed": [{"product_id": 2, "sku_id": "b", "quantity": 1, "code": "EXCEPTION",
                    "error": "Persisted query hash for 'cartItemV2' is no longer valid"}]}})
    res = heb.cart_add_many(s, [{"product_id": "1", "sku_id": "a", "quantity": 1},
                                {"product_id": "2", "sku_id": "b", "quantity": 1}])
    assert res["added"] == ["1"] and res["failed"][0]["product_id"] == "2"
    assert "no longer valid" in res["failed"][0]["error"]


def test_heb_choose_product_reads_sku(monkeypatch):
    # Shape of texas-grocery-mcp's product_search (models.Product)
    products = {"products": [{"sku": "4100012345", "product_id": "325173", "name": "H-E-B Cilantro",
                              "price": 0.58, "available": True, "size": "1 bunch"}]}
    s = FakeServer({heb.T_SEARCH: products})

    from mealagent import llm
    monkeypatch.setattr(llm, "complete",
                        lambda *a, **kw: '{"index": 0, "pkg_qty": 1, "pkg_unit": "bunch"}')
    pick = heb.choose_product(s, "cilantro", "0.5 bunch")
    assert pick["product_id"] == "325173" and pick["sku_id"] == "4100012345"
    assert pick["price"] == 0.58 and s.calls[0][1]["fields"] == ["standard"]


def test_mcp_client_round_trip():
    """Opens a real stdio server, calls tools, and closes cleanly."""
    import sys
    from pathlib import Path

    from mealagent.sources.mcp_client import MCPServer

    script = Path(__file__).with_name("echo_server.py")
    with MCPServer(f'"{sys.executable}" "{script}"') as s:
        assert {"echo", "needs_login"} <= set(s.tools())
        assert s.call("echo", text="hi") == {"text": "hi"}
        with pytest.raises(AuthRequired):
            s.call("needs_login")


def test_ollama_provider(monkeypatch):
    import httpx

    from mealagent import llm
    sent = {}

    class Res:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": "<think>hmm</think>\n[1, 2]"}}

    def post(url, json, timeout):
        sent.update(url=url, body=json)
        return Res()

    monkeypatch.setattr(llm, "PROVIDER", "ollama")
    monkeypatch.setattr(llm, "MODEL", "qwen3:4b")
    monkeypatch.setattr(httpx, "post", post)
    assert llm.complete("sys", "user") == "[1, 2]"
    assert sent["url"].endswith("/api/chat") and sent["body"]["model"] == "qwen3:4b"
    assert sent["body"]["messages"][0] == {"role": "system", "content": "sys"}


def test_heb_session_state(tmp_path, monkeypatch):
    import json
    import time

    from mealagent.sources import heb_session as hs
    monkeypatch.setattr(hs, "AUTH_PATH", tmp_path / "auth.json")
    token = lambda secs: json.dumps({"renewTime": (time.time() + secs) * 1000})

    state = hs._save({"cookies": [{"name": "sat", "domain": ".heb.com", "expires": -1}],
                      "origins": [{"origin": "https://accounts.heb.com", "localStorage": []},
                                  {"origin": "https://www.heb.com",
                                   "localStorage": [{"name": "reese84", "value": token(600)}]}]})
    assert state["origins"][0]["origin"] == "https://www.heb.com"   # the server reads origins[0]
    assert hs.load() == state and hs.signed_in(state) and hs._reese84_ok(state)
    stale = {"origins": [{"localStorage": [{"name": "reese84", "value": token(30)}]}]}
    assert not hs._reese84_ok(stale) and not hs.signed_in({"cookies": []})


def test_heb_choose_product_survives_bad_model_reply(monkeypatch):
    products = {"products": [{"sku": "1", "product_id": "10", "name": "H-E-B Black Beans",
                              "price": 0.98, "size": "15 oz"},
                             {"sku": "2", "product_id": "20", "name": "Organic Black Beans"}]}
    s = FakeServer({heb.T_SEARCH: products})
    from mealagent import llm
    replies = iter(["", '{"index": 0, "pkg_qty": 1, "pkg_unit": "can"}'])
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: next(replies))
    assert heb.choose_product(s, "black beans", "1 can")["pkg_unit"] == "can"   # retried

    calls = []
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: calls.append(kw) or "sorry")
    pick = heb.choose_product(s, "black beans", "1 can")
    assert len(calls) == 2 and calls[0]["json_mode"]
    assert pick["product_id"] == "10" and (pick["pkg_qty"], pick["pkg_unit"]) == (15.0, "oz")

    monkeypatch.setattr(llm, "complete", lambda *a, **kw: '{"index": 7, "pkg_qty": 1, "pkg_unit": "ea"}')
    assert heb.choose_product(s, "black beans", "1 can")["product_id"] == "10"   # out of range


def test_ollama_json_mode(monkeypatch):
    import httpx

    from mealagent import llm
    sent = {}

    class Res:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": "", "thinking": '{"a": 1}'}}

    monkeypatch.setattr(llm, "PROVIDER", "ollama")
    monkeypatch.setattr(httpx, "post", lambda url, json, timeout: sent.update(body=json) or Res())
    assert llm.complete("s", "u", json_mode=True) == '{"a": 1}'
    assert sent["body"]["format"] == "json"


def test_heb_label_size_beats_model_reading(monkeypatch):
    products = {"products": [{"sku": "1", "product_id": "10",
                              "name": "H-E-B Crushed Red Pepper Spice, 1.5 oz", "price": 2.48}]}
    s = FakeServer({heb.T_SEARCH: products})
    from mealagent import llm
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: '{"index": 0, "pkg_qty": 1, "pkg_unit": "oz"}')
    pick = heb.choose_product(s, "crushed red pepper", "1 tsp")
    assert (pick["pkg_qty"], pick["pkg_unit"]) == (1.5, "oz")


def test_heb_signed_out_search_is_not_an_empty_result():
    s = FakeServer({heb.T_SEARCH: {"products": [], "auth_required_for_full_data": True,
                                   "fallback_reason": "No authentication cookies available"}})
    with pytest.raises(AuthRequired):
        heb.search(s, "quinoa")


@pytest.mark.parametrize("name,size", [
    ("H-E-B Fresh Chopped Cilantro - Single Serve, .75 oz", (0.75, "oz")),
    ("H-E-B Crushed Red Pepper Spice, 1.5 oz", (1.5, "oz")),
    ("H-E-B Black Beans, 15 oz", (15.0, "oz")),
])
def test_heb_size_from_name(name, size):
    assert heb._size_from({"name": name}) == size


def test_heb_model_can_say_nothing_fits(monkeypatch):
    s = FakeServer({heb.T_SEARCH: {"products": [
        {"sku": "1", "product_id": "10", "name": "Tony Chachere's Instant Creole Roux Mix, 5 oz"}]}})
    from mealagent import llm
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: '{"index": -1, "reason": "not curry roux"}')
    assert heb.choose_product(s, "japanese curry roux", "1 package") is None


def test_bundle_is_a_bunch():
    from mealagent import units
    assert units.canon("Bundle") == "bunch"
    assert heb._size_from({"name": "Fresh Collard Greens, 1 Bundle"}) == (1.0, "bunch")


def test_heb_keeps_model_count_for_produce_sold_each(monkeypatch):
    s = FakeServer({heb.T_SEARCH: {"products": [
        {"sku": "1", "product_id": "10", "name": "Fresh Yellow Onion, Avg. 0.6 lb", "price": 0.56}]}})
    from mealagent import llm
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: '{"index": 0, "pkg_qty": 1, "pkg_unit": "ea"}')
    pick = heb.choose_product(s, "onion", "1 ea")
    assert (pick["pkg_qty"], pick["pkg_unit"]) == (1, "ea")


@pytest.mark.parametrize("reply,name,want", [
    ('{"index": 0, "pkg_qty": 1, "pkg_unit": "ct"}', "H-E-B Large Brown Eggs, 12 ct", (12.0, "ea")),
    ('{"index": 0, "pkg_qty": 1, "pkg_unit": "32 oz"}', "H-E-B Greek Yogurt - Plain, 32 oz", (32.0, "oz")),
    ('{"index": 0, "pkg_qty": 1, "pkg_unit": "tub"}', "Fresh Thing", (1.0, "ea")),
])
def test_heb_odd_model_units(monkeypatch, reply, name, want):
    s = FakeServer({heb.T_SEARCH: {"products": [{"sku": "1", "product_id": "10", "name": name}]}})
    from mealagent import llm
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: reply)
    pick = heb.choose_product(s, "x", "1 ea")
    assert (pick["pkg_qty"], pick["pkg_unit"]) == want


def test_heb_size_fractions_and_gallons():
    assert heb._size_from({"name": "H-E-B Reduced Fat 2% Milk, 1/2 gal"}) == (0.5, "gallon")


def test_heb_one_can_is_one_can(monkeypatch):
    s = FakeServer({heb.T_SEARCH: {"products": [
        {"sku": "1", "product_id": "10", "name": "H-E-B Garbanzo Beans, 15 oz", "price": 0.92}]}})
    from mealagent import llm
    monkeypatch.setattr(llm, "complete", lambda *a, **kw: '{"index": 0, "pkg_qty": 3, "pkg_unit": "can"}')
    pick = heb.choose_product(s, "chickpeas", "3 can")
    assert (pick["pkg_qty"], pick["pkg_unit"]) == (1.0, "can")


def test_heb_sold_by_the_pound():
    assert heb._size_from({"name": "H-E-B Fresh Atlantic Salmon Fillet, lb"}) == (1.0, "lb")


def test_heb_server_ignores_imperva_script_on_real_pages():
    pytest.importorskip("texas_grocery_mcp")
    from mealagent.sources import heb_server
    page = '<script src="/_Incapsula_Resource?x=1"></script><script id="__NEXT_DATA__">{}</script>'
    block = '<html><script src="/_Incapsula_Resource?x=1"></script>Please verify you are a human</html>'
    assert not heb_server._detect_real_block(None, page)
    assert heb_server._detect_real_block(None, block)


RECIPE_PAGE = """<html><head>
<script type="application/ld+json">{"@context": "https://schema.org", "@graph": [
  {"@type": "WebPage", "name": "ignore me"},
  {"@type": ["Recipe", "NewsArticle"], "name": "Smitten&#39;s Lentil Soup",
   "recipeIngredient": ["1 <b>large</b> onion, diced", "2 cups red lentils", ""],
   "prepTime": "PT15M", "cookTime": "PT1H", "recipeYield": ["4", "4 servings"],
   "recipeCategory": "Soup", "recipeCuisine": ["Turkish"], "keywords": "lentils, weeknight"}]}
</script></head><body></body></html>"""


def test_reads_recipe_data_from_a_page():
    from mealagent.sources import web_recipe
    d = web_recipe.find_recipe(RECIPE_PAGE)
    r = web_recipe.to_web_recipe(d, "https://example.com/lentil-soup/")
    assert r["title"] == "Smitten's Lentil Soup"
    assert r["ingredient_lines"] == ["1 large onion, diced", "2 cups red lentils"]
    assert r["total_minutes"] == 75 and r["servings"] == 4
    assert r["tags"][:3] == ["soup", "turkish", "lentils"]
    assert r["id"].startswith("web-") and r["id"] == web_recipe.to_web_recipe(d, "https://example.com/lentil-soup")["id"]
    assert web_recipe.find_recipe("<html>no recipe here</html>") is None


def test_bad_links_are_refused_before_fetching():
    from mealagent.sources import web_recipe
    for url in ("example.com/soup", "file:///etc/passwd", "javascript:alert(1)"):
        with pytest.raises(web_recipe.NotARecipe):
            web_recipe.fetch(url)


PASTED = """# Grandma's Chicken Soup
Serves 6 | Total time: 1 hour 30 minutes

Ingredients
- 1 whole chicken (about 4 lb)
- 3 carrots, sliced
For the noodles:
• 2 cups egg noodles
Salt and pepper to taste

Instructions
1. Put the chicken in a pot.
2. Add 2 cups water."""


def test_reads_a_pasted_recipe():
    from mealagent.sources import web_recipe
    r = web_recipe.parse_text(PASTED)
    assert r["title"] == "Grandma's Chicken Soup"
    assert r["ingredient_lines"] == ["1 whole chicken (about 4 lb)", "3 carrots, sliced",
                                     "2 cups egg noodles", "Salt and pepper to taste"]
    assert r["total_minutes"] == 90 and r["servings"] == 6
    # No headings: the lines that start with an amount, up to the steps.
    r = web_recipe.parse_text("Pesto Pasta\n1 lb spaghetti\n½ cup pesto\nDirections\n2 cups water")
    assert r["title"] == "Pesto Pasta" and r["ingredient_lines"] == ["1 lb spaghetti", "½ cup pesto"]
    with pytest.raises(web_recipe.NotARecipe):
        web_recipe.parse_text("   \n ")
    with pytest.raises(web_recipe.NotARecipe):
        web_recipe.text_recipe("Soup", ["", "  "])
    a = web_recipe.text_recipe("Soup", ["1 leek"])
    assert a["id"].startswith("web-text-") and a == web_recipe.text_recipe("Soup", [" 1 leek ", ""])


def test_heb_list_replaces_same_name_and_adds_by_name(monkeypatch):
    from mealagent.sources import heb_lists
    sent = []

    def fake(op, variables, field):
        sent.append((op, variables))
        return {"getShoppingListsV2": {"lists": [{"id": "old", "name": "Week of Oct 19"},
                                                  {"id": "keep", "name": "g"}]},
                "createShoppingList": {"id": "new", "name": "Week of Oct 19"},
                "deleteShoppingLists": {"lists": [{"id": "keep"}]},
                "addToShoppingListV2Minimal": {"id": "new", "itemPage": {"items": [{"id": 1}, {"id": 2}]}},
                }[op]

    monkeypatch.setattr(heb_lists, "_call", fake)
    r = heb_lists.make("Week of Oct 19", [{"product_id": "42", "name": "cilantro", "quantity": 2},
                                          {"product_id": None, "name": "anchovies", "quantity": 1}], "639")
    assert r == {"id": "new", "name": "Week of Oct 19", "items": 2, "replaced": True}
    ops = [op for op, _ in sent]
    assert ops == ["getShoppingListsV2", "deleteShoppingLists", "createShoppingList", "addToShoppingListV2Minimal"]
    assert sent[1][1] == {"input": {"ids": ["old"]}}                         # only the same-named list
    assert sent[3][1]["input"]["listItems"] == [
        {"item": {"productId": "42"}, "quantityOrWeight": {"quantity": 2}},
        {"item": {"genericName": "anchovies"}, "quantityOrWeight": {"quantity": 1}}]


def test_heb_list_errors_are_raised(monkeypatch):
    import httpx

    from mealagent.sources import heb_lists, heb_session
    monkeypatch.setattr(heb_session, "load", lambda: {"cookies": [
        {"name": "sat", "domain": ".heb.com", "expires": -1, "value": "x"}]})

    class Res:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    replies = iter([{"errors": [{"message": "Cannot query field x"}]},
                    {"data": {"createShoppingListV2": {"code": "DUPLICATE", "message": "Name taken", "title": "t"}}}])
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Res(next(replies)))
    with pytest.raises(heb_lists.ToolError, match="Cannot query field"):
        heb_lists.lists()
    with pytest.raises(heb_lists.ToolError, match="Name taken"):
        heb_lists.create("x", "639")


@pytest.fixture
def claude(monkeypatch):
    """Claude answered by a local stand-in, through the real SDK: (requests sent, reply to give)."""
    import json

    import anthropic
    import httpx2

    from mealagent import llm
    sent, reply = [], {"status": 200, "stop_reason": "end_turn", "text": "{}"}

    def answer(request):
        sent.append(json.loads(request.content))
        if reply["status"] != 200:
            return httpx2.Response(reply["status"], json={"type": "error", "error": {
                "type": "error", "message": "Your credit balance is too low"}})
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "x", "stop_sequence": None,
            "stop_reason": reply["stop_reason"], "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                        {"type": "text", "text": reply["text"]}]})

    real = anthropic.Anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: real(
        max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(answer)), **kw))
    monkeypatch.setattr(llm, "PROVIDER", "anthropic")
    monkeypatch.setattr(llm, "MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    return sent, reply


def test_claude_parses_many_lines_at_once(claude):
    import json

    from mealagent import normalize
    sent, reply = claude
    line = {"item": "Cumin", "qty": 2, "unit": "tsp", "optional": False, "perishable": False, "staple": True}
    reply["text"] = json.dumps({"lines": [line, {**line, "item": "Salt"}]})
    out = normalize._parse_with_llm(["2 tsp cumin", "2 tsp salt"])
    assert [(p["item"], p["staple"]) for p in out] == [("cumin", False), ("salt", True)]
    assert len(sent) == 1 and sent[0]["output_config"]["format"]["schema"] == normalize.LINES_SCHEMA
    assert "Return ONLY" not in sent[0]["system"]


def test_claude_schemas_are_closed():
    """Claude refuses a schema whose objects allow other keys."""
    from mealagent import normalize

    def objects(s):
        if isinstance(s, dict):
            if s.get("type") == "object":
                yield s
            for v in s.values():
                yield from objects(v)

    for schema in (normalize.LINES_SCHEMA, normalize.DENSITY_SCHEMA, heb.PICK_SCHEMA):
        for o in objects(schema):
            assert o["additionalProperties"] is False and set(o["required"]) == set(o["properties"])


def test_claude_problems_are_said_in_words(claude, monkeypatch):
    from mealagent import db, llm, normalize
    sent, reply = claude
    for status, words in ((401, "API key"), (404, "MEALAGENT_MODEL"), (429, "limiting"), (400, "credit balance")):
        reply["status"] = status
        with pytest.raises(llm.ModelError, match=words):
            llm.complete("s", "u")
    reply.update(status=200, stop_reason="max_tokens")
    with pytest.raises(llm.ModelError, match="stopped early"):
        llm.complete("s", "u")

    # a recipe added meanwhile is read roughly, says so, and isn't cached that way
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    conn, notes = db.connect(":memory:"), []
    assert normalize.parse_lines(conn, ["2 limes"], on_error=notes.append)[0]["item"] == "lime"
    assert "API key" in notes[0]
    assert conn.execute("SELECT COUNT(*) FROM parse_cache").fetchone()[0] == 0


def test_nyt_photo_comes_from_the_recipe_data():
    from mealagent.sources.nyt_server import photo
    tall, wide = {"url": "https://s/x-verticalTwoByThree735.jpg"}, {"url": "https://s/x-mediumThreeByTwo440.jpg"}
    assert photo({"image": {"crops": [tall, wide]}}) == wide["url"]
    assert photo({"image": {"crops": [tall]}}) == tall["url"]
    for none in ({}, {"image": None}, {"image": {"crops": []}}):
        assert photo(none) is None


def test_nyt_sign_in_is_read_from_the_browser():
    from mealagent.sources.nyt_session import credentials
    s = {"name": "NYT-S", "value": "0^abc%2Fdef"}
    assert credentials([s, {"name": "regi_cookie", "value": "regi_id=12345678"}]) == ("0^abc%2Fdef", "12345678")
    assert credentials([s, {"name": "nyt-jkidd", "value": "uid%3D87654321%26lastRequest%3D1"}]) == (
        "0^abc%2Fdef", "87654321")
    assert credentials([s, {"name": "nyt-jkidd", "value": "uid=0&lastRequest=1"}]) is None       # signed out
    assert credentials([{"name": "regi_cookie", "value": "regi_id=12345678"}]) is None
    assert credentials([]) is None


def test_nyt_sign_in_is_kept_only_if_it_works(monkeypatch):
    from contextlib import nullcontext

    from mealagent.sources import nyt, nyt_session
    monkeypatch.delenv("NYT_S_COOKIE", raising=False)
    for box, saved in (({"results": [], "total": 54}, True), ({"error": "auth_required"}, False),
                       ({"error": "network_error", "message": "offline"}, False)):
        srv, envs = FakeServer({nyt.T_SAVED: box, nyt.T_LOGIN: {"ok": True, "verified": False}}), []
        monkeypatch.setattr(nyt, "server", lambda env: envs.append(env) or nullcontext(srv))
        if saved:
            assert nyt_session.save("c", "1") == 54
        else:
            with pytest.raises(nyt_session.NotSignedIn):
                nyt_session.save("c", "1")
        assert (nyt.T_LOGIN in [c[0] for c in srv.calls]) is saved
        assert envs == [{"NYT_S_COOKIE": "c", "NYT_USER_ID": "1"}]


def test_heb_stores_read_like_the_site(monkeypatch):
    from mealagent.sources import heb_stores

    def store(number, name, miles, ways):
        return {"distanceMiles": miles, "store": {
            "storeNumber": number, "name": name, "latitude": 29.4, "longitude": -98.5,
            "address": {"streetAddress": "516 S FLORES STREET", "locality": "SAN ANTONIO", "region": "TX",
                        "postalCode": "78204-1217"},
            "storeFulfillments": [{"name": w} for w in ways]}}

    monkeypatch.setattr(heb_stores, "request", lambda op, q, v: {"searchStoresByAddress": {"stores": [
        store(718, "South Flores Market H-E-B", 1.1, ["PICK_UP_IN_STORE"]),
        store(699, "Nogalitos H-E-B", 0.8, ["CURBSIDE_PICKUP", "CURBSIDE_DELIVERY"])]}})
    near, far = heb_stores.search("78204")
    assert (near["id"], near["curbside"], near["delivery"]) == ("699", True, True)
    assert (far["street"], far["city"], far["zip"]) == ("516 S Flores Street", "San Antonio, TX", "78204")
    assert far["curbside"] is False
    assert far["url"] == "https://www.heb.com/heb-store/tx/san-antonio/south-flores-market-h-e-b-718"
    monkeypatch.setattr(heb_stores, "request", lambda op, q, v: {"searchStoresByAddress": None})
    assert heb_stores.search("nowhere") == []
