"""Turn raw ingredient lines into {item, qty, unit, optional, perishable, staple}.

A model (Claude or a local one, see llm.py) does the parsing in batches (it's very good at "1 (15-ounce) can chickpeas,
drained and rinsed"), and every result is cached in SQLite so a line is only ever
parsed once. A small regex parser is the offline fallback and is used in tests.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from fractions import Fraction

from . import llm, units

SYSTEM = """You normalize recipe ingredient lines for a grocery shopping list.
For each input line return an object with:
  item: short canonical grocery name, singular, lowercase, no prep words, but
        keep words that change which product you'd buy
        ("2 garlic cloves, minced" -> "garlic"; "kosher salt" -> "kosher salt";
         "1 (15-oz) can chickpeas" -> "chickpeas"; "1 pound ground beef" ->
         "ground beef"; "10 ounces frozen peas" -> "frozen peas";
         "2 tablespoons white miso" -> "white miso")
  qty: number or null       unit: one of g, kg, oz, lb, ml, l, tsp, tbsp, cup,
        fl oz, ea, clove, bunch, can, head, sprig, stalk, slice, package, pinch
        (for "1 (15-ounce) can" use qty 1, unit "can")
  optional: true if the line says optional / to taste / for serving / garnish
  perishable: false for dry goods, oils, spices, canned and frozen goods
  staple: true for things most kitchens keep (salt, pepper, oil, flour, sugar,
          common spices, butter)
Return ONLY a JSON array, same order and length as the input."""

# For a local model: one line per request, held to this shape by Ollama.
ONE_LINE = SYSTEM.split("Return ONLY")[0] + "The input is ONE line. Return ONLY its JSON object."
LINE_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["item", "qty", "unit", "optional", "perishable", "staple"],
               "properties": {"item": {"type": "string"}, "qty": {"type": ["number", "null"]},
                              "unit": {"type": ["string", "null"]}, "optional": {"type": "boolean"},
                              "perishable": {"type": "boolean"}, "staple": {"type": "boolean"}}}
# For Claude: many lines per request, as one object holding the list.
LINES_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["lines"],
                "properties": {"lines": {"type": "array", "items": LINE_SCHEMA}}}
MANY_LINES = (SYSTEM.split("Return ONLY")[0]
              + 'Return {"lines": [...]} with one object per input line, in the same order.')

_UNICODE_FRAC = {"½": "1/2", "⅓": "1/3", "⅔": "2/3", "¼": "1/4", "¾": "3/4",
                 "⅛": "1/8", "⅜": "3/8", "⅝": "5/8", "⅞": "7/8"}
_QTY = r"(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"
_LINE = re.compile(rf"^\s*{_QTY}?(?:\s*(?:to|-|–)\s*{_QTY})?\s*([a-zA-Z.]+)?\s*(.*)$")
_STAPLES = {"salt", "kosher salt", "black pepper", "pepper", "olive oil", "vegetable oil",
            "flour", "sugar", "butter", "water", "neutral oil", "canola oil",
            "sea salt", "flaky salt", "extra-virgin olive oil", "unsalted butter",
            "all-purpose flour", "granulated sugar", "salt and pepper", "salt and black pepper", "oil"}
_MODIFIERS = r"boneless|skinless|bone-in|skin-on|fresh|freshly ground|packed|loosely packed|about"


def _num(s: str | None) -> float | None:
    if not s:
        return None
    return float(sum(Fraction(p) for p in s.split()))


def parse_line_fallback(raw: str) -> dict:
    s = raw
    for k, v in _UNICODE_FRAC.items():
        s = s.replace(k, f" {v}")
    s = re.sub(r"\([^)]*\)", "", s)                        # drop "(15-ounce)" asides
    s = re.sub(rf"\b({_MODIFIERS})\b,?", "", s, flags=re.I)     # "boneless, skinless chicken"
    s = re.sub(rf"(?<=[a-zA-Z])\s*/\s*{_QTY}\s*[a-zA-Z.]+", "", s, count=1)  # "4 cups/32 ounces" -> "4 cups"
    m = _LINE.match(s)
    qty_lo, qty_hi, maybe_unit, rest = m.groups() if m else (None, None, None, s)
    qty = _num(qty_hi) or _num(qty_lo)                       # ranges: buy for the high end
    unit = units.canon(maybe_unit)
    if maybe_unit and units.dimension(unit).startswith("count:") and unit not in units.COUNT:
        rest, unit = f"{maybe_unit} {rest}", "ea"            # it was a word, not a unit
    item = rest.split(",")[0]
    item = re.sub(r"\b(fresh|chopped|minced|diced|sliced|large|small|medium|"
                  r"finely|roughly|thinly|grated|peeled|plus more|of|to taste)\b", "", item, flags=re.I)
    item = re.sub(r"\s+", " ", item).strip().lower()
    if item.endswith("es") and item[:-2] in ("tomato", "potato"):
        item = item[:-2]
    elif item.endswith("s") and not item.endswith("ss") and len(item) > 3:
        item = item[:-1]
    low = raw.lower()
    return {"raw": raw, "item": item or None, "qty": qty, "unit": unit,
            "optional": any(w in low for w in ("optional", "to taste", "for serving", "garnish")),
            "perishable": True, "staple": _is_staple(item)}


def _is_staple(item: str | None) -> bool:
    """"salt and black pepper" is a staple when every part is."""
    return bool(item) and all(part in _STAPLES for part in re.split(r"\s+(?:and|or)\s+", item))


DENSITY_SYSTEM = """You estimate kitchen measurements. For the ingredient given, as a
recipe would measure it (chopped, grated or as sold), say roughly how many grams one
US cup of it weighs. Return ONLY JSON: {"grams_per_cup": <number>}"""
DENSITY_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["grams_per_cup"],
                  "properties": {"grams_per_cup": {"type": "number"}}}


def guess_density(item: str) -> float | None:
    """Rough grams per milliliter from the model, or None if its answer isn't usable.
    Answers outside 10-500 g a cup (lighter than chips, heavier than honey) are refused."""
    try:
        reply = json.loads(llm.complete(DENSITY_SYSTEM, item, max_tokens=60, json_mode=DENSITY_SCHEMA))
        grams = float(reply["grams_per_cup"])
    except (ValueError, KeyError, TypeError, llm.ModelError):
        return None
    return round(grams / units.VOLUME["cup"], 3) if 10 <= grams <= 500 else None


def _tidy(raw: str, p: dict) -> dict:
    """Fix what models get wrong in ways that cost money: odd units and staple guesses."""
    p["raw"] = raw
    p["item"] = (p.get("item") or "").strip().lower() or None
    unit = units.canon(p.get("unit"))
    if unit not in units.MASS and unit not in units.VOLUME and unit not in units.COUNT:
        unit = "ea"                                      # "lemon", "taste", "packed cup"...
    if unit in units.COUNT and unit != "ea":
        # Models read prep words as units ("6 garlic cloves, thinly sliced" -> slice).
        # Keep a count unit only if the line names it before its first comma.
        head = re.sub(r"\([^)]*\)", "", raw.split(",")[0]).lower()
        if not re.search(rf"\b{unit}(e?s)?\b", head):
            unit = next((u for u in units.COUNT if u != "ea" and re.search(rf"\b{u}(e?s)?\b", head)), "ea")
    p["unit"] = unit
    try:
        p["qty"] = float(p["qty"]) if p.get("qty") is not None else None
    except (TypeError, ValueError):
        p["qty"] = None
    # Models call garlic, rice and cumin staples, which would leave them off the list.
    # Use the fixed list; `review` learns the rest from your cart edits.
    p["staple"] = _is_staple(p["item"])
    return p


def _parse_with_llm(lines: list[str]) -> list[dict]:
    if llm.PROVIDER == "ollama":
        # JSON mode keeps a small model from writing out its reasoning instead of answering.
        return [_tidy(l, json.loads(llm.complete(ONE_LINE, l, max_tokens=300, json_mode=LINE_SCHEMA)))
                for l in lines]
    out = json.loads(llm.complete(MANY_LINES, json.dumps(lines), json_mode=LINES_SCHEMA))["lines"]
    if len(out) != len(lines):
        raise ValueError("parser returned a different number of lines")
    return [_tidy(raw, p) for raw, p in zip(lines, out)]


def parse_lines(conn, lines: list[str], use_llm: bool = True, batch: int = llm.PARSE_BATCH,
                on_error: Callable[[str], None] = lambda why: None) -> list[dict]:
    """Parse lines, using the cache first, then the model, then the regex fallback.
    on_error(why) is called when the model failed and the fallback was used."""
    cached = {r["raw"]: json.loads(r["json"]) for r in conn.execute(
        f"SELECT raw, json FROM parse_cache WHERE raw IN ({','.join('?' * len(lines))})",
        lines)} if lines else {}
    todo = [l for l in dict.fromkeys(lines) if l not in cached]
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        keep = True
        try:
            parsed = _parse_with_llm(chunk) if use_llm else [parse_line_fallback(l) for l in chunk]
        except Exception as e:
            # Model unavailable or gave bad output: use the rough parser for now, but
            # don't cache it, so the next sync retries these lines with the model.
            parsed, keep = [parse_line_fallback(l) for l in chunk], False
            on_error(str(e))
        for p in parsed:
            cached[p["raw"]] = p
            if keep:
                conn.execute("INSERT OR REPLACE INTO parse_cache (raw, json) VALUES (?,?)",
                             (p["raw"], json.dumps(p)))
    conn.commit()
    return [cached[l] for l in lines]
