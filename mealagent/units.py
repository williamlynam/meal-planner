"""Unit canonicalization and conversion.

Everything collapses to one of three dimensions:
  mass   -> grams ("g")
  volume -> milliliters ("ml")
  count  -> the count noun itself ("ea", "clove", "bunch", "can", ...)

Volume<->mass uses DENSITY (g per ml) for common pantry goods; anything else
falls back to one package and is flagged on the shopping list.
"""
from __future__ import annotations

MASS = {"g": 1, "gram": 1, "kg": 1000, "oz": 28.3495, "ounce": 28.3495,
        "lb": 453.592, "pound": 453.592}
VOLUME = {"ml": 1, "l": 1000, "liter": 1000, "tsp": 4.92892, "teaspoon": 4.92892,
          "tbsp": 14.7868, "tablespoon": 14.7868, "cup": 236.588, "fl oz": 29.5735,
          "pint": 473.176, "quart": 946.353, "gallon": 3785.41}
COUNT = {"ea", "clove", "bunch", "can", "head", "sprig", "stalk", "slice",
         "package", "pinch", "dash", "piece"}
ALIASES = {"tablespoons": "tbsp", "tbs": "tbsp", "t": "tbsp", "teaspoons": "tsp",
           "cups": "cup", "c": "cup", "ounces": "oz", "pounds": "lb", "lbs": "lb",
           "grams": "g", "kilograms": "kg", "milliliters": "ml", "liters": "l",
           "cloves": "clove", "bunches": "bunch", "bundle": "bunch", "bundles": "bunch", "cans": "can", "heads": "head",
           "sprigs": "sprig", "stalks": "stalk", "slices": "slice", "pieces": "piece",
           "large": "ea", "medium": "ea", "small": "ea", "whole": "ea", "": "ea",
           None: "ea", "each": "ea", "ct": "ea", "count": "ea", "fluid ounce": "fl oz", "fluid ounces": "fl oz"}


def canon(unit: str | None) -> str:
    u = (unit or "").strip().lower().rstrip(".")
    u = ALIASES.get(u, u)
    if u.endswith("s") and u[:-1] in (MASS | VOLUME).keys() | COUNT:
        u = u[:-1]
    return u


def dimension(unit: str) -> str:
    u = canon(unit)
    if u in MASS:
        return "mass"
    if u in VOLUME:
        return "volume"
    return f"count:{u}"


def to_base(qty: float, unit: str) -> tuple[float, str]:
    """Convert to (amount, base_unit) where base_unit is g, ml, or the count noun."""
    u = canon(unit)
    if u in MASS:
        return qty * MASS[u], "g"
    if u in VOLUME:
        return qty * VOLUME[u], "ml"
    return qty, u


def same_dimension(a: str, b: str) -> bool:
    return dimension(a) == dimension(b)


# grams per milliliter, for converting cups/tbsp to package weights
DENSITY = {
    "rice": 0.78, "all-purpose flour": 0.53, "flour": 0.53, "bread flour": 0.55,
    "sugar": 0.85, "granulated sugar": 0.85, "brown sugar": 0.93, "powdered sugar": 0.51,
    "frozen peas": 0.61, "peas": 0.61, "walnuts": 0.42, "pecans": 0.42, "almonds": 0.6,
    "rolled oats": 0.38, "oats": 0.38, "panko": 0.25, "breadcrumbs": 0.45,
    "parmesan": 0.42, "cheddar": 0.47, "shredded mozzarella": 0.47,
    "honey": 1.42, "maple syrup": 1.32, "gochujang": 1.2, "miso": 1.15, "tomato paste": 1.1,
    "peanut butter": 1.08, "tahini": 1.0, "soy sauce": 1.15, "yogurt": 1.03,
    "greek yogurt": 1.05, "sour cream": 1.0, "heavy cream": 1.0, "milk": 1.03,
    "butter": 0.96, "olive oil": 0.91, "vegetable oil": 0.92, "chickpeas": 0.68,
    "black beans": 0.72, "lentils": 0.8, "quinoa": 0.72, "couscous": 0.73, "orzo": 0.72,
    "cornmeal": 0.65, "cocoa powder": 0.36, "chocolate chips": 0.72, "coconut milk": 0.98,
}


def convert(amount: float, base: str, target_base: str, item: str) -> float | None:
    """Convert between base units (g/ml) using DENSITY; None if not possible."""
    if base == target_base:
        return amount
    d = DENSITY.get(item)
    if d is None:
        return None
    if base == "ml" and target_base == "g":
        return amount * d
    if base == "g" and target_base == "ml":
        return amount / d
    return None
