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

## Setup on Windows

You need [Python 3.11+](https://www.python.org/downloads/windows/) (tick "Add
python.exe to PATH") and [Git](https://git-scm.com/download/win). Then, in
PowerShell from this folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1   # venv, both servers, HEB's browser, .env
.\.venv\Scripts\Activate.ps1                          # each new terminal
mealagent demo -k 3                                    # works with no accounts
```

Then connect your accounts, once:

1. Pick the model in `.env`. It's set to a local model through
   [Ollama](https://ollama.com) (`winget install Ollama.Ollama`, then
   `ollama pull qwen3:4b`), which costs nothing to run. To use Claude instead, set
   `MEALAGENT_LLM=anthropic` and paste your `ANTHROPIC_API_KEY`.
2. `mealagent stores <your zip>` and put your store's id in `.env` as `HEB_STORE_ID`.
3. `mealagent login nyt` asks for two values from your browser. On
   cooking.nytimes.com while logged in, press F12, then Application > Cookies >
   https://cooking.nytimes.com. Copy the `NYT-S` value, and the `regi_id`
   number inside `regi_cookie`.
4. `mealagent login heb` opens your own Edge (or Chrome) on H‑E‑B's sign-in page;
   sign in, then press Enter in PowerShell. After that the app briefly reopens that
   browser off-screen to renew H‑E‑B's short-lived bot check whenever it talks to H‑E‑B.
5. `mealagent doctor` checks all of the above and says what to fix.

On macOS or Linux the same works with `python3 -m venv .venv`,
`pip install -e '.[live,dev]'` and `playwright install chromium`.

## In your browser

```powershell
mealagent ui
```

opens the planner at http://127.0.0.1:8765. It runs only on your computer.

- **This week** makes a plan. **Keep** a recipe to hold it, **Swap** one to replace
  just that recipe, and read the shopping list with HEB products and prices.
  **Find HEB products** fills in anything without a product, showing progress.
  **Add to HEB cart…** lists exactly what will be added and adds nothing until
  you confirm. Afterwards, **Check my HEB cart** learns from your edits.
  **Change** on a line searches HEB, so you can pick a different product (it's kept
  for future plans) or mark that you already have the ingredient this week.
- **Recipes** is your library. Search it, add a recipe to your next plan, and log
  that you cooked something, with a rating.
- **Pantry** tracks what you have. Exact amounts come off the shopping list; leave
  the amount blank for "enough", or set 0 when you run out. Leftovers from an order
  land here with a 7-day use-by date. **Also covers** says what an item stands in for
  (Better Than Bouillon covers chicken broth and stock, a lemon covers lemon juice);
  the planner suggests common ones, and covered ingredients stay off the list while
  you have the item. **Always have** lists staples, which never go on the list.
- **Fix HEB connection** (top right) is for when HEB changes its website and adding
  to the cart stops working: you add and remove one item in an HEB window, and the
  planner learns HEB's new request ids from it.

The command line below does the same things.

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

- `mealagent sync --reparse` parses the recipes you already have again, for
  example after switching models. It doesn't download anything.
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
| `llm.py` | the model behind parsing and product picks: Ollama (local) or Claude |
| `normalize.py` | the model parses ingredient lines in batches; results are cached; regex fallback |
| `units.py` | g / ml / count canonical units, densities for cup→weight conversion |
| `optimizer.py` | recipe-set selection and shopping list math |
| `learn.py` | preferences from ratings and tags; SKU confidence; auto-staples |
| `sources/` | MCP client plus NYT and HEB adapters |
| `service.py` | making plans, matching products, filling the cart; shared by the commands and the UI |
| `web.py`, `ui/index.html` | the browser UI (`mealagent ui`) |
| `cli.py` | the commands above |

## Next steps

- Recipes from any site: paste a link and save it like an NYT recipe.
- A weekly scheduled `plan`.
- Swap detection in `review`: match new cart items to ingredients automatically.
- Servings scaling (recipes store `servings`; the optimizer doesn't scale yet).
