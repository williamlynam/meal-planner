import pytest

from mealagent import db, learn, normalize, units
from mealagent.optimizer import Ingredient as I, Package as P, Recipe as R, plan, shopping_list
from mealagent.sample import PACKAGES, RECIPES


def test_units_roundtrip():
    assert units.to_base(1, "cup") == pytest.approx((236.588, "ml"))
    assert units.to_base(2, "lbs")[1] == "g"
    assert units.canon("Cloves") == "clove"
    assert units.dimension("bunch") == "count:bunch"


@pytest.mark.parametrize("raw,item,qty,unit", [
    ("2 garlic cloves, minced", "garlic clove", 2, "ea"),
    ("1 ½ cups chopped fresh cilantro", "cilantro", 1.5, "cup"),
    ("3 to 4 tablespoons olive oil", "olive oil", 4, "tbsp"),
    ("1 (15-ounce) can chickpeas, drained", "chickpea", 1, "can"),
    ("Kosher salt, to taste", "kosher salt", None, "ea"),
])
def test_fallback_parser(raw, item, qty, unit):
    p = normalize.parse_line_fallback(raw)
    assert p["item"] == item and p["qty"] == qty and p["unit"] == unit


def test_shared_ingredient_reduces_waste():
    pkgs = {"cilantro": P(1, "bunch", 0.6), "lime": P(1, "ea", 0.35)}
    a = R("a", "A", [I("cilantro", 0.5, "bunch")])
    b = R("b", "B", [I("cilantro", 0.5, "bunch")])
    c = R("c", "C", [I("lime", 1, "ea")])
    lines = {l.item: l for l in shopping_list([a, b], pkgs, {}, set())}
    assert lines["cilantro"].packages == 1 and lines["cilantro"].waste_frac == 0
    # With equal preference, the planner pairs the two cilantro recipes.
    assert {r.id for r in plan([a, b, c], 2, packages=pkgs).recipes} == {"a", "b"}


def test_pantry_and_staples_are_subtracted():
    r = R("a", "A", [I("parmesan", 2, "oz"), I("salt", 1, "tsp")])
    lines = shopping_list([r], {"parmesan": P(6, "oz", 5)}, {"parmesan": (3, "oz")}, {"salt"})
    assert [l.item for l in lines] == ["parmesan"] and lines[0].packages == 0


def test_density_conversion_and_unknown_flagged():
    r = R("a", "A", [I("rice", 6, "cup"), I("mystery paste", 2, "tbsp")])
    pkgs = {"rice": P(32, "oz", 2.8, False), "mystery paste": P(8, "oz", 4, False)}
    lines = {l.item: l for l in shopping_list([r], pkgs, {}, set())}
    assert lines["rice"].packages == 2 and not lines["rice"].note   # 6 cups ≈ 1107 g > 907 g
    assert lines["mystery paste"].packages == 1 and "assuming 1" in lines["mystery paste"].note


def test_greedy_path_matches_exhaustive_on_sample():
    from mealagent.optimizer import Weights
    prefs = {"s1": 0.8, "s3": 0.5}
    full = plan(RECIPES, 3, prefs, PACKAGES)
    greedy = plan(RECIPES, 3, prefs, PACKAGES, weights=Weights(exhaustive_limit=0))
    assert greedy.score == pytest.approx(full.score, abs=0.5)


def test_must_include():
    p = plan(RECIPES, 3, packages=PACKAGES, must_include=["s7"])
    assert "s7" in {r.id for r in p.recipes}


def test_learning_loop():
    conn = db.connect(":memory:")
    for r in ({"id": "x", "title": "X", "tags": ["thai"]}, {"id": "y", "title": "Y", "tags": ["thai"]},
              {"id": "z", "title": "Z", "tags": ["french"]}):
        db.upsert_recipe(conn, r)
    learn.rate(conn, "x", 5, again=True)
    prefs = learn.recipe_preferences(conn)
    assert prefs["x"] > prefs["y"] > prefs["z"]          # tag affinity carries over to y

    conn.execute("INSERT INTO ingredient (item) VALUES ('salt')")
    learn.record_cart_feedback(conn, None, "salt", "p1", "removed")
    learn.record_cart_feedback(conn, None, "salt", "p1", "removed")
    assert conn.execute("SELECT staple FROM ingredient WHERE item='salt'").fetchone()[0] == 1


def test_parse_cache():
    conn = db.connect(":memory:")
    out = normalize.parse_lines(conn, ["2 limes", "2 limes"], use_llm=False)
    assert out[0]["item"] == "lime" and len(out) == 2
    assert conn.execute("SELECT COUNT(*) FROM parse_cache").fetchone()[0] == 1


def test_failed_model_parse_is_not_cached(monkeypatch):
    conn = db.connect(":memory:")

    def boom(lines):
        raise ConnectionError("ollama not running")

    monkeypatch.setattr(normalize, "_parse_with_llm", boom)
    out = normalize.parse_lines(conn, ["2 limes"])
    assert out[0]["item"] == "lime"
    assert conn.execute("SELECT COUNT(*) FROM parse_cache").fetchone()[0] == 0


def test_sync_skips_fully_parsed_recipes(monkeypatch):
    from typer.testing import CliRunner

    from mealagent import cli
    from mealagent.sources import nyt

    conn = db.connect(":memory:")
    monkeypatch.setattr(db, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(normalize, "_parse_with_llm",
                        lambda lines: [normalize.parse_line_fallback(l) for l in lines])
    fetched = []

    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(nyt, "server", lambda: Srv())
    monkeypatch.setattr(nyt, "list_all_saved", lambda s, pages: ([{"id": "1"}, {"id": "2"}], True))

    def get(s, rid):
        fetched.append(rid)
        return {"id": rid, "title": rid, "ingredient_lines": [f"{rid} lime"], "tags": []}

    monkeypatch.setattr(nyt, "get", get)
    run = lambda *args: CliRunner().invoke(cli.app, ["sync", *args])
    assert run().exit_code == 0 and fetched == ["1", "2"]
    assert run().exit_code == 0 and fetched == ["1", "2"]          # nothing left to do
    assert run("--refresh").exit_code == 0 and fetched[2:] == ["1", "2"]


@pytest.mark.parametrize("raw,item,qty,unit", [
    ("2 pounds boneless, skinless chicken thighs, cut into 1-inch cubes", "chicken thigh", 2, "lb"),
    ("4 cups/32 ounces chicken broth", "chicken broth", 4, "cup"),
    ("5 packed cups/5 ounces baby spinach", "baby spinach", 5, "cup"),
])
def test_fallback_parser_drops_modifiers_and_alternates(raw, item, qty, unit):
    p = normalize.parse_line_fallback(raw)
    assert p["item"] == item and p["qty"] == qty and p["unit"] == unit


def test_combined_staples():
    assert normalize.parse_line_fallback("Salt and black pepper")["staple"]
    assert not normalize.parse_line_fallback("Salt and 2 limes")["staple"]


def test_local_model_parses_one_line_per_request(monkeypatch):
    import json

    from mealagent import llm
    calls = []

    def fake(system, user, **kw):
        calls.append((user, kw.get("json_mode")))
        return json.dumps({"item": "Garlic", "qty": "6", "unit": "cloves", "optional": False,
                           "perishable": True, "staple": True})

    monkeypatch.setattr(llm, "PROVIDER", "ollama")
    monkeypatch.setattr(llm, "complete", fake)
    out = normalize._parse_with_llm(["6 garlic cloves", "1 lemon, for serving"])
    assert [c[0] for c in calls] == ["6 garlic cloves", "1 lemon, for serving"]
    assert calls[0][1] is normalize.LINE_SCHEMA
    # numbers as strings, plural units and the small model's staple guess are corrected
    assert out[0] == {**out[0], "item": "garlic", "qty": 6.0, "unit": "clove", "staple": False}


def test_odd_units_become_ea():
    p = normalize._tidy("1 lemon", {"item": "lemon", "qty": 1, "unit": "lemon"})
    assert p["unit"] == "ea"


@pytest.mark.parametrize("raw,unit,want", [
    ("6 garlic cloves, thinly sliced", "slice", "clove"),
    ("2 medium leeks, trimmed and sliced", "slice", "ea"),
    ("1 (1-inch) piece fresh ginger, peeled", "piece", "piece"),
    ("1 large russet potato, cut into pieces", "piece", "ea"),
    ("1 (15-ounce) can black beans, rinsed", "can", "can"),
])
def test_prep_words_are_not_units(raw, unit, want):
    assert normalize._tidy(raw, {"item": "x", "qty": 1, "unit": unit})["unit"] == want


def test_unmatched_ingredients_are_not_free():
    pkgs = {"cilantro": P(1, "bunch", 0.6), "lime": P(1, "ea", 0.35), "x": P(1, "ea", 5.0)}
    known = R("known", "Known", [I("cilantro", 1, "bunch"), I("lime", 1, "ea")])
    unknown = R("unknown", "Unknown", [I(f"thing{i}", 1, "ea") for i in range(4)])
    assert plan([known, unknown], 1, packages=pkgs).recipes[0].id == "known"


def test_match_all_sizes_for_one_recipe(monkeypatch):
    from typer.testing import CliRunner

    from mealagent import cli
    from mealagent.sources import heb

    conn = db.connect(":memory:")
    monkeypatch.setattr(db, "connect", lambda *a, **k: conn)
    for rid in ("1", "2"):
        db.upsert_recipe(conn, {"id": rid, "title": rid})
        db.set_ingredients(conn, rid, [{"raw": "2 lb chicken thighs", "item": "chicken thigh",
                                        "qty": 2, "unit": "lb"}])

    class Srv:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    asked = []
    monkeypatch.setattr(heb, "server", lambda: Srv())
    monkeypatch.setattr(heb, "choose_product", lambda s, item, need, line="": asked.append((item, need)) or {
        "product_id": "9", "sku_id": None, "name": "Thighs", "pkg_qty": 2, "pkg_unit": "lb",
        "price": 7.0, "reason": ""})
    assert CliRunner().invoke(cli.app, ["match", "--all"]).exit_code == 0
    assert asked == [("chicken thigh", "907 g")]           # one recipe's 2 lb, asked once


def test_optional_ingredients_are_bought_and_marked():
    a = R("a", "A", [I("lemon", 1, "ea", optional=True), I("parsley", 1, "bunch", optional=True),
                     I("salt", 1, "tsp", optional=True)])
    b = R("b", "B", [I("lemon", 1, "ea")])
    lines = {l.item: l for l in shopping_list([a, b], {"lemon": P(1, "ea", 0.5)}, {}, {"salt"})}
    assert set(lines) == {"lemon", "parsley"}                    # staples still stay off
    assert lines["parsley"].optional and lines["parsley"].packages == 1
    assert not lines["lemon"].optional and lines["lemon"].packages == 2   # one recipe needs it


@pytest.mark.parametrize("item,d", [
    ("basmati rice", 0.78), ("light brown sugar", 0.93), ("white miso", 1.15),
    ("panko bread crumbs", 0.25), ("ground cardamom", 0.5), ("fresh dill", 0.15),
    ("baby spinach", 0.12), ("worcestershire sauce", 1.0), ("canned diced tomatoes", 1.0),
    ("shredded monterey jack or mexican blend cheese", 0.45), ("caraway seeds", 0.55),
    ("chicken thigh", None),
])
def test_rough_densities(item, d):
    assert units.density(item) == d


def test_cups_count_packages_sold_by_weight():
    # 2 cups (473 ml) of basmati rice from a 2 lb bag (about 1163 ml of rice): one bag,
    # counted, not "assume 1 package"; the leftover is in the recipe's unit.
    line = shopping_list([R("a", "A", [I("basmati rice", 2, "cup")])],
                         {"basmati rice": P(2, "lb", 3.62)}, {}, set())[0]
    assert line.packages == 1 and line.note == "" and line.leftover == pytest.approx(1163.1 - 473.2, abs=1)


def test_model_density_for_the_rest(monkeypatch):
    from mealagent import llm, service
    conn = db.connect(":memory:")
    db.upsert_recipe(conn, {"id": "1", "title": "Dessert"})
    db.set_ingredients(conn, "1", [{"raw": "1 cup dulce de leche", "item": "dulce de leche", "qty": 1, "unit": "cup"},
                                   {"raw": "1 cup basmati rice", "item": "basmati rice", "qty": 1, "unit": "cup"}])
    conn.executemany("INSERT INTO sku_pref (item, product_id, name, pkg_qty, pkg_unit, price) VALUES (?,?,?,?,?,?)",
                     [("dulce de leche", "1", "Dulce, 13.4 oz", 13.4, "oz", 3.0), ("basmati rice", "2", "Rice", 2, "lb", 3.6)])
    conn.commit()
    asked = []
    monkeypatch.setattr(llm, "complete", lambda s, item, **k: asked.append(item) or '{"grams_per_cup": 300}')
    assert service.fill_densities(conn) == ["dulce de leche"]               # rice needed no asking
    assert asked == ["dulce de leche"] and units.density("dulce de leche") == pytest.approx(1.268, abs=0.001)
    assert service.fill_densities(conn) == [] and asked == ["dulce de leche"]   # asked once
    monkeypatch.setattr(llm, "complete", lambda *a, **k: '{"grams_per_cup": 5000}')
    assert normalize.guess_density("x") is None                             # nonsense refused
