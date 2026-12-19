"""Pick the set of recipes that best fits your taste while wasting the least food.

score(set) = Σ preference(r)
           - waste_weight   * Σ (unused fraction of each perishable package bought)
           - cost_weight    * estimated cost
           + variety_weight * (distinct tags / total tags)

Waste is what makes shared ingredients win: two recipes that each use half a
bunch of cilantro buy one bunch and waste nothing; a recipe that uses a
tablespoon wastes most of a bunch.

Exhaustive search when the number of combinations is small (30 choose 4 is
27,405 sets, which takes well under a second), otherwise greedy plus pairwise
swaps until no swap improves the score.
"""
from __future__ import annotations

import itertools
import math
from collections import defaultdict
from dataclasses import dataclass, field

from . import units


@dataclass
class Ingredient:
    item: str
    qty: float | None
    unit: str
    optional: bool = False


@dataclass
class Recipe:
    id: str
    title: str
    ingredients: list[Ingredient]
    tags: list[str] = field(default_factory=list)
    minutes: int | None = None


@dataclass
class Package:
    qty: float              # package size
    unit: str
    price: float | None = None
    perishable: bool = True


UNKNOWN_PRICE = 3.0      # $ per package for scoring, until any product has a price


@dataclass
class Weights:
    waste: float = 1.5
    cost: float = 0.05      # per dollar
    variety: float = 1.0
    exhaustive_limit: int = 200_000


@dataclass
class LineItem:
    item: str
    need: float             # in base units
    base_unit: str
    on_hand: float
    packages: int
    leftover: float         # base units left after cooking
    waste_frac: float       # perishable leftover as a fraction of one package
    cost: float | None
    used_by: list[str]
    note: str = ""
    optional: bool = False  # every recipe using it marks it optional ("for serving", "garnish")


@dataclass
class Plan:
    recipes: list[Recipe]
    score: float
    lines: list[LineItem]

    @property
    def cost(self) -> float:
        return sum(l.cost or 0 for l in self.lines)

    @property
    def waste(self) -> float:
        return sum(l.waste_frac for l in self.lines)


def requirements(recipes: list[Recipe], staples: set[str]) -> dict[tuple[str, str], tuple[float, list[str], bool]]:
    """Sum quantities per (item, base_unit) across recipes, skipping staples:
    {(item, base): (amount, recipes using it, whether every use is optional)}."""
    need: dict[tuple[str, str], list] = defaultdict(lambda: [0.0, [], True])
    for r in recipes:
        for ing in r.ingredients:
            if not ing.item or ing.item in staples:
                continue
            amt, base = units.to_base(ing.qty if ing.qty is not None else 1, ing.unit)
            slot = need[(ing.item, base)]
            slot[0] += amt
            slot[2] = slot[2] and ing.optional
            if r.title not in slot[1]:
                slot[1].append(r.title)
    return {k: (v[0], v[1], v[2]) for k, v in need.items()}


def shopping_list(recipes, packages: dict[str, Package], pantry: dict[str, tuple[float, str]],
                  staples: set[str]) -> list[LineItem]:
    lines = []
    for (item, base), (amt, used_by, optional) in sorted(requirements(recipes, staples).items()):
        have = 0.0
        if item in pantry:
            if pantry[item][0] is None:                  # "I have enough" (no amount given)
                have = amt
            else:
                p_amt, p_base = units.to_base(*pantry[item])
                if p_base == base:
                    have = p_amt
        short = max(0.0, amt - have)
        pkg = packages.get(item)
        if short == 0:
            lines.append(LineItem(item, amt, base, have, 0, have - amt, 0.0, 0.0, used_by,
                                  optional=optional))
            continue
        if pkg is None:
            lines.append(LineItem(item, amt, base, have, 1, 0.0, 0.0, None, used_by,
                                  note="no package size yet: assuming 1", optional=optional))
            continue
        pkg_amt, pkg_base = units.to_base(pkg.qty, pkg.unit)
        if pkg_base != base:
            converted = units.convert(pkg_amt, pkg_base, base, item)
            if converted is None:
                lines.append(LineItem(item, amt, base, have, 1, 0.0, 0.0, pkg.price, used_by,
                                      note=f"recipe uses {base}, package sold in {pkg_base}: assuming 1",
                                      optional=optional))
                continue
            pkg_amt = converted
        n = math.ceil(short / pkg_amt - 1e-9)
        leftover = n * pkg_amt - short
        waste = (leftover / pkg_amt) if pkg.perishable else 0.0
        cost = n * pkg.price if pkg.price is not None else None
        lines.append(LineItem(item, amt, base, have, n, leftover, waste, cost, used_by, optional=optional))
    return lines


def score_set(recipes, prefs, packages, pantry, staples, w: Weights) -> tuple[float, list[LineItem]]:
    lines = shopping_list(recipes, packages, pantry, staples)
    pref = sum(prefs.get(r.id, 0.0) for r in recipes)
    waste = sum(l.waste_frac for l in lines)
    # An item with no known price would otherwise count as free, which makes recipes
    # full of unmatched ingredients look cheapest. Price those at a typical package.
    prices = sorted(p.price for p in packages.values() if p.price is not None)
    typical = prices[len(prices) // 2] if prices else UNKNOWN_PRICE
    cost = sum(typical * l.packages if l.cost is None else l.cost for l in lines)
    tags = [t for r in recipes for t in r.tags]
    variety = (len(set(tags)) / len(tags)) if tags else 1.0
    return pref - w.waste * waste - w.cost * cost + w.variety * variety, lines


def plan(candidates: list[Recipe], k: int, prefs: dict[str, float] | None = None,
         packages: dict[str, Package] | None = None,
         pantry: dict[str, tuple[float, str]] | None = None,
         staples: set[str] | None = None, weights: Weights | None = None,
         must_include: list[str] | None = None) -> Plan:
    prefs, packages, pantry = prefs or {}, packages or {}, pantry or {}
    staples, w = staples or set(), weights or Weights()
    fixed = [r for r in candidates if r.id in set(must_include or [])]
    pool = [r for r in candidates if r not in fixed]
    k_free = k - len(fixed)
    if k_free < 0 or k_free > len(pool):
        raise ValueError(f"can't pick {k} recipes from {len(candidates)} candidates")

    def evaluate(combo):
        s, lines = score_set(fixed + list(combo), prefs, packages, pantry, staples, w)
        return s, lines

    best = None
    if math.comb(len(pool), k_free) <= w.exhaustive_limit:
        for combo in itertools.combinations(pool, k_free):
            s, lines = evaluate(combo)
            if best is None or s > best[0]:
                best = (s, list(combo), lines)
    else:
        chosen: list[Recipe] = []
        for _ in range(k_free):                                    # greedy build
            r = max((r for r in pool if r not in chosen), key=lambda r: evaluate(chosen + [r])[0])
            chosen.append(r)
        improved = True
        while improved:                                            # pairwise swap
            improved = False
            base = evaluate(chosen)[0]
            for i, out in enumerate(chosen):
                for cand in pool:
                    if cand in chosen:
                        continue
                    trial = chosen[:i] + [cand] + chosen[i + 1:]
                    if evaluate(trial)[0] > base + 1e-9:
                        chosen, improved = trial, True
                        break
                if improved:
                    break
        s, lines = evaluate(chosen)
        best = (s, chosen, lines)
    return Plan(fixed + best[1], best[0], best[2])
