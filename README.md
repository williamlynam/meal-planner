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

1. Pick the model in `.env`. It's set to Claude: paste an API key from
   [platform.claude.com](https://platform.claude.com) as `ANTHROPIC_API_KEY`. To use a
   local model instead, which costs nothing to run, install
   [Ollama](https://ollama.com) (`winget install Ollama.Ollama`, then
   `ollama pull qwen3:4b`) and set `MEALAGENT_LLM=ollama`.
2. `mealagent ui` opens the planner. On its **Settings** page, sign in to H‑E‑B and NYT
   Cooking and choose your store on a map. Steps 3 to 5 do the same from PowerShell, so
   skip to 6 if you did that.
3. `mealagent stores <your zip>` lists stores; add `--use <store id>` to choose one.
4. `mealagent login nyt` opens a browser window on NYT's sign-in page; sign in,
   then press Enter in PowerShell. If that doesn't work for you,
   `mealagent login nyt --paste` takes two values from your own browser: on
   cooking.nytimes.com while logged in, press F12, then Application > Cookies >
   https://cooking.nytimes.com, and copy the `NYT-S` value and the `regi_id` number
   inside `regi_cookie`.
5. `mealagent login heb` opens your own Edge (or Chrome) on H‑E‑B's sign-in page;
   sign in, then press Enter in PowerShell. After that the app briefly reopens that
   browser off-screen to renew H‑E‑B's short-lived bot check whenever it talks to H‑E‑B.
6. `mealagent doctor` checks all of the above and says what to fix.

On macOS or Linux the same works with `python3 -m venv .venv`,
`pip install -e '.[live,dev]'` and `playwright install chromium`.

## As a desktop app

```powershell
mealagent shortcut
```

puts a **Meal Planner** shortcut on your Desktop and in the Start menu (right-click
it to pin it to the taskbar). It opens the planner in its own window, with no
terminal; closing the window stops it. It runs this folder's `.venv`, so pulling
updates with git is all it takes. Its log is `~/.mealagent/app.log`.
`mealagent app` does the same from a terminal.

## On a home server (Docker)

Runs on any x86-64 Linux machine with Docker Compose; no GPU needed, since Claude does
the model's work. Allow about 2 GB of memory, as it opens Chrome when it talks to HEB.

1. **On the PC you use now**, copy your recipes, plans and pantry into a folder
   (skip this to start fresh):

   ```powershell
   .\.venv\Scripts\mealagent export server-data
   ```

2. **On the server**, get the code and make the settings file and data folder:

   ```bash
   git clone https://github.com/williamlynam/meal-planner.git && cd meal-planner
   cp .env.example .env && chmod 600 .env
   mkdir -p data
   ```

   In `.env` set `ANTHROPIC_API_KEY`.
3. Copy what's inside `server-data` into the server's `data` folder. From the PC:

   ```powershell
   scp -r server-data/. you@your-server:meal-planner/data/
   ```

4. Start it, and open `http://your-server:8765`:

   ```bash
   docker compose up -d --build
   docker compose exec mealagent mealagent doctor     # checks the keys and sign-ins
   ```

5. On the **Settings** page, choose your store, then press **Sign in to HEB**. The HEB
   window runs on the server and shows inside the page; sign in there and press
   **I'm signed in**. To paste a password, use the box under the window. **Fix HEB
   connection** works the same way, and so does **Sign in to NYT** if you skipped step 1.

- **Password.** There's none unless you set `MEALAGENT_PASSWORD` in `.env`. Without one,
  any device on your network can use the planner, including filling your HEB cart, so
  leave it off only where you trust every device. The planner then answers only to
  home-network addresses (an IP, `homelab`, `homelab.lan`); if a reverse proxy gives it a
  name like `meals.example.com`, put that in `MEALAGENT_HOSTS`.
- **Ownership.** The container runs as user 1000, usually the first user on Ubuntu.
  If `id` says otherwise, add `PUID=` and `PGID=` lines to `.env`.
- **Updating:** `git pull && docker compose up -d --build`. Add `--pull --no-cache` to a
  `docker compose build` now and then to get a newer Chrome.
- **Backing up:** copy the `data` folder. It holds your HEB and NYT sign-ins, so keep it private.
- **From outside your home,** use a VPN such as Tailscale or WireGuard. Don't forward the
  port on your router: over plain http what you type, HEB password included, isn't encrypted.
  A reverse proxy with https works if it passes on the `Host` header and WebSockets.
- Use one copy at a time: the PC and the server each keep their own plans and pantry.

## In your browser

```powershell
mealagent ui
```

opens the planner at http://127.0.0.1:8765. It runs only on your computer.

- **This week** makes a plan. It's a draft (a new plan replaces it) until you add
  it to your HEB cart; then it's saved, dated that week. **Keep** a recipe to hold
  it, **Swap** one to replace just that recipe, **Rate** it, and read the shopping
  list with HEB products and prices.
  **Find HEB products** fills in anything without a product, showing progress.
  **Add to HEB cart…** lists exactly what will be added and adds nothing until
  you confirm. Afterwards, **Check my HEB cart** learns from your edits.
  **Add to HEB list…** instead makes an HEB shopping list named for the week
  ("Week of Oct 19") with every item and quantity, replacing a list of that name;
  ingredients without an HEB product go on by name. Either one saves the plan.
  Optional ingredients ("for serving", "garnish") are on the list too, marked
  *optional*. **Change** on a line searches HEB, so you can pick a different product (it's kept
  for future plans) or mark that you already have the ingredient this week. It also
  sets quantities: how much one package holds, in the recipe's units if you like
  (one garlic bulb is about 5 cloves, so 10 cloves buys 2 bulbs; kept for future
  plans), or a plain "buy 3" for this week only.
- **Recipes** is your library. Search it, **Add to plan**, and **Rate** recipes
  (a new rating replaces the old one). When you cooked a recipe comes from the
  plans you ordered. **Sync NYT recipes** pulls new saves
  from your NYT box. **Add a recipe from a link** takes NYT Cooking links and most
  recipe sites: it reads the recipe data the page publishes for search engines,
  opening the page in your browser off-screen when a site refuses plain requests.
  (`mealagent add URL` does the same from the command line.) **Paste text** takes
  a recipe copied from anywhere: the planner reads its title, ingredients, time and
  servings, and shows them for you to fix before adding it. Cards show each
  recipe's photo, author and rating. The ••• on a card can **Remove** a recipe:
  it's hidden, not deleted, so past plans keep it, and **Removed** lists them to
  restore. Recipes you unsave on NYT are hidden by the next sync and come back if
  you save them again.
- **History** lists the plans you ordered, by week, with their recipes and cost.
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
mealagent rate <recipe-id> 4 --again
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
- your rating for the recipe
- your average rating for its tags
- a penalty if you cooked it in the last 3 weeks (a plan you ordered counts as cooking it)

## Layout

| file | what it does |
|---|---|
| `schema.sql`, `db.py` | recipes, parsed ingredients, parse cache, SKU prefs, pantry, plans, cook log, cart events |
| `llm.py` | the model behind parsing and product picks: Ollama (local) or Claude |
| `normalize.py` | the model parses ingredient lines in batches; results are cached; regex fallback |
| `units.py` | g / ml / count canonical units; rough densities so cups convert to package weights (by name, by kind of ingredient, else asked of the model once) |
| `optimizer.py` | recipe-set selection and shopping list math |
| `learn.py` | preferences from ratings and tags; SKU confidence; auto-staples |
| `sources/` | MCP client plus NYT and HEB adapters |
| `service.py` | making plans, matching products, filling the cart; shared by the commands and the UI |
| `web.py`, `ui/` | the browser UI (`mealagent ui`) |
| `server.py`, `docker/` | running on a home server: optional password, the HEB window shown in the page |
| `cli.py` | the commands above |

## Next steps

- A weekly scheduled `plan`.
- Swap detection in `review`: match new cart items to ingredients automatically.
- Servings scaling (recipes store `servings`; the optimizer doesn't scale yet).
