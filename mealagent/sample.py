"""Sample recipes and packages so you can try the planner before wiring up NYT/HEB.

Ingredients are written already-normalized. Package sizes and prices are rough
placeholders, not HEB data.
"""
from .optimizer import Ingredient as I, Package as P, Recipe as R

RECIPES = [
    R("s1", "Chicken tinga tacos", [I("chicken thigh", 1.5, "lb"), I("chipotle in adobo", 1, "can"),
       I("white onion", 1, "ea"), I("cilantro", 0.5, "bunch"), I("lime", 2, "ea"),
       I("corn tortilla", 12, "ea")], ["mexican", "chicken"], 45),
    R("s2", "Black bean soup", [I("black beans", 2, "can"), I("white onion", 1, "ea"),
       I("cilantro", 0.5, "bunch"), I("lime", 1, "ea"), I("jalapeño", 1, "ea")],
      ["mexican", "vegetarian", "soup"], 40),
    R("s3", "Lemony orzo with peas", [I("orzo", 8, "oz"), I("frozen peas", 1, "cup"),
       I("lemon", 2, "ea"), I("parmesan", 2, "oz"), I("parsley", 0.25, "bunch")],
      ["italian", "vegetarian", "pasta"], 25),
    R("s4", "Sheet-pan gochujang chicken", [I("chicken thigh", 1.5, "lb"), I("gochujang", 3, "tbsp"),
       I("broccoli", 1, "head"), I("scallion", 4, "ea"), I("rice", 1.5, "cup")],
      ["korean", "chicken", "sheet pan"], 40),
    R("s5", "Fish tacos with slaw", [I("cod", 1, "lb"), I("red cabbage", 0.25, "head"),
       I("cilantro", 0.25, "bunch"), I("lime", 2, "ea"), I("corn tortilla", 8, "ea")],
      ["mexican", "fish"], 30),
    R("s6", "Pasta with parsley-walnut pesto", [I("spaghetti", 1, "lb"), I("parsley", 1, "bunch"),
       I("walnuts", 0.5, "cup"), I("parmesan", 2, "oz"), I("lemon", 1, "ea")],
      ["italian", "vegetarian", "pasta"], 25),
    R("s7", "Scallion pancakes", [I("scallion", 8, "ea"), I("all-purpose flour", 2, "cup")],
      ["chinese", "vegetarian"], 45),
    R("s8", "Roast salmon with herb sauce", [I("salmon", 1.5, "lb"), I("parsley", 0.5, "bunch"),
       I("dill", 0.5, "bunch"), I("lemon", 1, "ea")], ["fish"], 25),
]

PACKAGES = {
    "chicken thigh": P(1.5, "lb", 6.50), "chipotle in adobo": P(1, "can", 1.80, False),
    "white onion": P(1, "ea", 0.90), "cilantro": P(1, "bunch", 0.60), "lime": P(1, "ea", 0.35),
    "corn tortilla": P(30, "ea", 2.50), "black beans": P(1, "can", 0.95, False),
    "jalapeño": P(1, "ea", 0.15), "orzo": P(16, "oz", 1.90, False),
    "frozen peas": P(12, "oz", 1.70, False), "lemon": P(1, "ea", 0.60), "parmesan": P(6, "oz", 5.00),
    "parsley": P(1, "bunch", 0.80), "gochujang": P(17.6, "oz", 6.50, False),
    "broccoli": P(1, "head", 1.80), "scallion": P(6, "ea", 0.70), "rice": P(32, "oz", 2.80, False),
    "cod": P(1, "lb", 11.00), "red cabbage": P(1, "head", 2.50), "spaghetti": P(1, "lb", 1.40, False),
    "walnuts": P(8, "oz", 4.50, False), "all-purpose flour": P(5, "lb", 3.20, False),
    "salmon": P(1.5, "lb", 15.00), "dill": P(1, "bunch", 1.80),
}
