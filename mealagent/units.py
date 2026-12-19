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
    "rolled oats": 0.38, "oats": 0.38, "panko": 0.25, "breadcrumbs": 0.45, "bread crumbs": 0.45,
    "parmesan": 0.42, "cheddar": 0.47, "shredded mozzarella": 0.47,
    "honey": 1.42, "maple syrup": 1.32, "gochujang": 1.2, "miso": 1.15, "tomato paste": 1.1,
    "peanut butter": 1.08, "tahini": 1.0, "soy sauce": 1.15, "yogurt": 1.03,
    "greek yogurt": 1.05, "sour cream": 1.0, "heavy cream": 1.0, "milk": 1.03,
    "butter": 0.96, "olive oil": 0.91, "vegetable oil": 0.92, "chickpeas": 0.68,
    "black beans": 0.72, "lentils": 0.8, "quinoa": 0.72, "couscous": 0.73, "orzo": 0.72,
    "cornmeal": 0.65, "cocoa powder": 0.36, "chocolate chips": 0.72, "coconut milk": 0.98,
    "cornstarch": 0.54, "mayonnaise": 0.95, "capers": 0.6, "sauerkraut": 0.7, "ginger": 0.45,
    "red pepper flakes": 0.35, "red-pepper flakes": 0.35, "crushed red pepper": 0.35,
    "panko bread crumbs": 0.25,
}

# Rough grams per milliliter by kind of ingredient, for names not in DENSITY. Rough
# is enough: the result is rounded up to whole packages anyway.
KINDS = [
    (r"\b(seeds?)\b", 0.55),
    (r"\b(ground|powder|paprika|cinnamon|cumin|cardamom|turmeric|nutmeg|cloves|allspice|"
     r"coriander|chili powder|seasoning|spice|garam masala|curry powder)\b", 0.5),
    (r"\b(flakes)\b", 0.35),
    (r"\b(basil|mint|dill|parsley|cilantro|sage|chives|tarragon|thyme|rosemary|oregano|herbs?)\b", 0.15),
    (r"\b(spinach|arugula|kale|lettuce|greens|chard|escarole|watercress|mesclun)\b", 0.12),
    (r"\b(shredded|grated)\b.*\bcheese\b|\bcheese\b.*\b(shredded|grated|blend)\b|\b(mozzarella|jack|"
     r"cheddar|gruyere|pecorino)\b", 0.45),
    (r"\b(feta|goat cheese|ricotta|cottage cheese|cream cheese)\b", 0.8),
    (r"\b(broth|stock|water|milk|cream|juice|wine|vinegar|sauce|buttermilk|coconut water|beer|"
     r"syrup|dressing|salsa|pesto|ketchup|mustard|mayo)\b", 1.0),
    (r"\b(canned|crushed|diced|whole peeled|tomatoes)\b", 1.0),
    (r"\b(beans|rice|grains?|farro|barley|bulgur|lentils|split peas)\b", 0.75),
    (r"\b(flour|starch|meal)\b", 0.55),
    (r"\b(sugar)\b", 0.85),
    (r"\b(nuts?|almonds|cashews|peanuts|pistachios|hazelnuts)\b", 0.5),
    (r"\b(chips|crackers|cereal|croutons|pretzels|popcorn)\b", 0.15),
    (r"\b(onions?|shallots?|peppers?|celery|carrots?|cucumbers?|zucchini|squash|potato(es)?|"
     r"mango|apples?|pears?|pineapple|berries|grapes|corn|mushrooms?|cabbage|cauliflower|broccoli)\b", 0.6),
]

# Rough densities the model gave for ingredients matching nothing above
# (catalog.load_densities fills this from the database).
LEARNED: dict[str, float] = {}


def density(item: str | None) -> float | None:
    """Grams per milliliter for an ingredient, roughly: its own entry, else the
    longest known name inside it ("basmati rice" -> rice), else its kind (ground
    spices, fresh herbs, leafy greens, liquids...), else what the model guessed."""
    import re

    if not item:
        return None
    name = item.lower().strip()
    if name in DENSITY:
        return DENSITY[name]
    inside = [k for k in DENSITY if re.search(rf"\b{re.escape(k)}\b", name)]
    if inside:
        return DENSITY[max(inside, key=len)]
    for pattern, d in KINDS:
        if re.search(pattern, name):
            return d
    return LEARNED.get(name)


def convert(amount: float, base: str, target_base: str, item: str) -> float | None:
    """Convert between base units (g/ml) using density(); None if not possible."""
    if base == target_base:
        return amount
    d = density(item)
    if d is None:
        return None
    if base == "ml" and target_base == "g":
        return amount * d
    if base == "g" and target_base == "ml":
        return amount / d
    return None
