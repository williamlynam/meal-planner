# meal-agent

Picks NYT Cooking recipes that share ingredients, builds a shopping list that
wastes as little as possible, and fills your HEB cart after you approve it.
It learns from what you cook, how you rate it, and how you edit the cart.

```
NYT Cooking MCP ──► sync ──► SQLite ◄── learn (ratings, cart edits, pantry)
                                │
                                ▼
                     plan (optimizer) ──► match (HEB products) ──► cart (you approve)
                                                                       │
                                                         review ◄──────┘ (after you edit on heb.com)
```

Both integrations are community MCP servers that use **unofficial** access:
[texas-grocery-mcp](https://pypi.org/project/texas-grocery-mcp/) for HEB and
[nyt-cooking-mcp](https://glama.ai/mcp/servers/cmrmhmvpfn) for NYT Cooking. Use
your own subscription, keep volume personal-scale, and expect breakage when
either site changes.

## Try it now (no accounts)

```bash
pip install -e '.[dev]'
mealagent demo -k 3
pytest
```

## Setup

1. `cp .env.example .env` and fill in `ANTHROPIC_API_KEY`.
2. Install the NYT Cooking MCP server per its README; set `NYT_MCP_COMMAND`
   and `NYT_COOKIE`.
3. `pip install "texas-grocery-mcp[browser]" && playwright install chromium`,
   set `HEB_STORE_ID`, and log in to HEB once through it.
4. `mealagent tools` lists both servers' tool names. If they differ from the
   defaults in `.env`, update the `*_TOOL_*` variables. Argument names are set
   in `sources/nyt.py` and `sources/heb.py`; check those against the
   server's schemas too.

## Weekly loop

```bash
mealagent sync                     # pull saved recipes, parse ingredients (cached)
mealagent plan -k 4 --max-minutes 45
mealagent match 1                  # find HEB products for new ingredients
mealagent plan -k 4                # re-plan with real package sizes and prices
mealagent cart 2                   # shows the diff; nothing is added until you say yes
# ...edit the cart on heb.com, check out...
mealagent review 2                 # learns kept/removed items
mealagent cooked <recipe-id> -r 4 --again
```

Other useful commands:

- `mealagent pantry parmesan --qty 4 --unit oz` records something on hand.
- `mealagent pantry olive-oil --qty 0` means you're out, so buy it.
- `mealagent pantry kosher-salt --staple` marks something you always have.
- `mealagent prefer cilantro <product_id> --pkg-qty 1 --pkg-unit bunch --price 0.6`
  pins a product. Use this after swapping one on heb.com.

## How the planner chooses

`optimizer.py` scores every combination of k recipes from the top-N candidates
by preference. When there are too many combinations, it uses greedy selection
plus pairwise swaps instead.

```
score = Σ preference − 1.5·waste − 0.05·$ + 1.0·variety
```

**Waste** is the unused fraction of each *perishable* package you'd buy. This
term is what makes recipes that share ingredients win: two half-bunch cilantro
recipes waste nothing, while one tablespoon of cilantro wastes most of a bunch.
Non-perishables never count as waste. Leftovers are written to the pantry
with a 7-day expiry, so next week's plan uses them up first.

Tune the weights with `--waste-weight` and `--cost-weight`. Preference comes from
`learn.py`, and every part of it is plain SQL you can inspect:

- a bonus for recipes in your saved box
- your ratings for the recipe
- your average rating for its tags
- a penalty if you cooked it in the last 3 weeks

## Layout

| file | what it does |
|---|---|
| `schema.sql`, `db.py` | recipes, parsed ingredients, parse cache, SKU prefs, pantry, plans, cook log, cart events |
| `normalize.py` | Claude parses ingredient lines in batches; results are cached; regex fallback |
| `units.py` | g / ml / count canonical units, densities for cup→weight conversion |
| `optimizer.py` | recipe-set selection and shopping list math |
| `learn.py` | preferences from ratings and tags; SKU confidence; auto-staples |
| `sources/` | MCP client plus NYT and HEB adapters |
| `cli.py` | the commands above |

## Next steps

- Web UI at `meals.wlynam.com` (FastAPI) for approving plans and cart diffs from
  your phone, plus a weekly scheduled `plan`.
- Swap detection in `review`: match new cart items to ingredients automatically.
- Servings scaling (recipes store `servings`; the optimizer doesn't scale yet).
