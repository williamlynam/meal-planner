"""Recipes from any site, by link.

Most recipe sites embed the recipe for search engines as schema.org JSON-LD
(<script type="application/ld+json"> with "@type": "Recipe"): name, ingredient
lines, times, yield. That is read here and mapped onto the same recipe shape NYT
recipes use. NYT Cooking links go through your NYT subscription instead
(see service.import_recipe), since those pages need a login.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from urllib.parse import urlparse

from .nyt import _minutes, to_recipe

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}
NYT_LINK = re.compile(r"cooking\.nytimes\.com/recipes/(\d+)")
_LD = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


class NotARecipe(ValueError):
    """The link isn't a page the planner can read a recipe from."""


def _is_recipe(d) -> bool:
    t = d.get("@type") if isinstance(d, dict) else None
    return t == "Recipe" or (isinstance(t, list) and "Recipe" in t)


def _walk(data):
    """Every dict in a JSON-LD block: top level, lists, @graph and mainEntity."""
    if isinstance(data, list):
        for x in data:
            yield from _walk(x)
    elif isinstance(data, dict):
        yield data
        for k in ("@graph", "mainEntity", "mainEntityOfPage"):
            if isinstance(data.get(k), (list, dict)):
                yield from _walk(data[k])


def find_recipe(page: str) -> dict | None:
    for block in _LD.findall(page):
        try:
            data = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        for d in _walk(data):
            if _is_recipe(d):
                return d
    return None


def _clean(text: str) -> str:
    """Ingredient text as shown: no HTML tags or entities, single spaces."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(text)))).strip()


def to_web_recipe(d: dict, url: str) -> dict:
    r = to_recipe(d)
    r["id"] = "web-" + hashlib.sha1(url.split("#")[0].rstrip("/").encode()).hexdigest()[:12]
    r["url"] = url
    r["title"] = _clean(r["title"])
    r["ingredient_lines"] = [l for l in (_clean(x) for x in r["ingredient_lines"]) if l]
    if r["total_minutes"] is None:                       # some sites give only prep and cook
        parts = [_minutes(d.get(k)) for k in ("prepTime", "cookTime")]
        r["total_minutes"] = sum(p for p in parts if p) or None
    extra = []
    for k in ("recipeCategory", "recipeCuisine"):
        v = d.get(k)
        extra += v if isinstance(v, list) else [v] if v else []
    r["tags"] = list(dict.fromkeys([_clean(t).lower() for t in extra] + r["tags"]))[:20]
    return r


_OG_IMAGE = re.compile(r"""<meta[^>]+(?:property|name)=["']og:image["'][^>]*content=["']([^"']+)""", re.I)


def page_image(url: str, use_browser: bool = False) -> str | None:
    """A recipe page's photo: the one in its recipe data, else its og:image (the
    picture shown when the page is shared). With use_browser, a site that refuses
    plain requests is opened off-screen. None when the page can't be read."""
    import httpx

    from .nyt import _image
    page = ""
    try:
        res = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=20)
        page = res.text if res.status_code == 200 else ""
    except httpx.HTTPError:
        pass
    if not page and use_browser:
        from .heb_session import page_html
        try:
            page = page_html(url)
        except Exception:
            return None
    d = find_recipe(page)
    img = _image(d.get("image")) if d else None
    m = _OG_IMAGE.search(page)
    return img or (html.unescape(m.group(1)) if m else None)


def fetch(url: str) -> dict:
    """Read the recipe at a link. Raises NotARecipe when there isn't one to read."""
    import httpx

    url = url.strip()
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise NotARecipe("Paste the full link, starting with https://")
    page, final_url = "", url
    try:
        res = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
        if res.status_code == 200:
            page, final_url = res.text, str(res.url)
    except httpx.HTTPError:
        pass
    d = find_recipe(page)
    if not d:
        # Many big recipe sites refuse plain requests (403) or build the page in the
        # browser; open it in your browser, off-screen, like a normal visit.
        from .heb_session import page_html
        try:
            d = find_recipe(page_html(url))
        except Exception as e:
            raise NotARecipe(f"Couldn't open that link ({type(e).__name__}: {e}).") from e
    if not d:
        raise NotARecipe("That page doesn't include a recipe the planner can read.")
    r = to_web_recipe(d, final_url)
    if not r["ingredient_lines"]:
        raise NotARecipe("Found a recipe on that page, but no ingredient list.")
    return r


# ---- Pasted text ----

_INGREDIENTS = re.compile(r"^\W*ingredients?\b.{0,30}$", re.I)
_STOP = re.compile(r"^\W*(instructions?|directions?|method|steps?|preparation|how to make( it)?|"
                   r"to make|notes?|nutrition|equipment)\b.{0,30}$", re.I)
_AMOUNT = re.compile(r"^\s*(\d|[½⅓⅔¼¾⅛⅜⅝⅞]|(a|an|one|two|three|four|half|pinch|dash|handful|"
                     r"juice|zest|salt|kosher salt|freshly|black pepper)\b)", re.I)
_BULLET = re.compile(r"^\s*([-–•*·▢□☐◦]|\d+\.(?=\s+\D))\s*")
_TIME = re.compile(r"\b(total time|total|ready in|time)\s*:?\s*([^\n|,;]+)", re.I)
_SERVES = re.compile(r"\b(serves|servings|yield|yields|makes)\s*:?\s*(\d+)", re.I)


def parse_text(text: str) -> dict:
    """A recipe pasted as text: {title, ingredient_lines, total_minutes, servings}.
    Ingredients are the lines under an "Ingredients" heading up to "Instructions"
    (or "Directions", "Method"...); without headings, the lines that start with an
    amount. Section labels like "For the sauce:" are skipped."""
    lines = [_clean(l) for l in text.replace("\r", "").split("\n")]
    lines = [l for l in lines if l]
    if not lines:
        raise NotARecipe("Paste a recipe first.")
    title = next((re.sub(r"^#+\s*", "", l) for l in lines
                  if not _INGREDIENTS.match(l) and not _AMOUNT.match(l)), "Pasted recipe")
    start = next((i for i, l in enumerate(lines) if _INGREDIENTS.match(l)), None)
    found = []
    if start is not None:
        for l in lines[start + 1:]:
            if _STOP.match(l):
                break
            if l.endswith(":"):                          # "For the sauce:"
                continue
            found.append(_BULLET.sub("", l))
    else:
        for l in lines:
            if _STOP.match(l):
                break
            if l != title and _AMOUNT.match(_BULLET.sub("", l)):
                found.append(_BULLET.sub("", l))
    time = _TIME.search(text)
    serves = _SERVES.search(text)
    return {"title": title[:120], "ingredient_lines": [l for l in found if l],
            "total_minutes": _minutes(time.group(2)) if time else None,
            "servings": float(serves.group(2)) if serves else None}


def text_recipe(title: str, ingredient_lines: list[str], total_minutes: int | None = None,
                servings: float | None = None) -> dict:
    """A recipe you typed or pasted, in the shape NYT and linked recipes use."""
    lines = [_clean(l) for l in ingredient_lines if _clean(l)]
    title = _clean(title) or "Pasted recipe"
    if not lines:
        raise NotARecipe("Add at least one ingredient.")
    key = (title + "\n" + "\n".join(lines)).encode()
    return {"id": "web-text-" + hashlib.sha1(key).hexdigest()[:12], "title": title, "url": None,
            "servings": servings, "total_minutes": total_minutes, "tags": [],
            "ingredient_lines": lines}
