-- Recipes pulled from NYT Cooking (your saved box + anything the agent fetched).
CREATE TABLE IF NOT EXISTS recipe (
  id            TEXT PRIMARY KEY,          -- NYT recipe id
  title         TEXT NOT NULL,
  url           TEXT,
  servings      REAL,
  total_minutes INTEGER,
  tags          TEXT,                      -- JSON list: cuisine, meal type, protein...
  saved         INTEGER DEFAULT 0,         -- 1 if in your NYT recipe box
  fetched_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One row per ingredient line, raw and normalized.
CREATE TABLE IF NOT EXISTS recipe_ingredient (
  recipe_id  TEXT REFERENCES recipe(id) ON DELETE CASCADE,
  line_no    INTEGER,
  raw        TEXT NOT NULL,
  item       TEXT,                         -- canonical name, e.g. "cilantro"
  qty        REAL,
  unit       TEXT,                         -- canonical unit (see units.py)
  optional   INTEGER DEFAULT 0,
  PRIMARY KEY (recipe_id, line_no)
);

-- Cache so each distinct ingredient line is only sent to the LLM once.
CREATE TABLE IF NOT EXISTS parse_cache (
  raw   TEXT PRIMARY KEY,
  json  TEXT NOT NULL
);

-- Canonical ingredient metadata: perishability and the pantry-staple flag.
CREATE TABLE IF NOT EXISTS ingredient (
  item          TEXT PRIMARY KEY,
  perishable    INTEGER DEFAULT 1,         -- leftovers count as waste
  staple        INTEGER DEFAULT 0,         -- assume on hand unless pantry says out
  restock_days  REAL                       -- learned rebuy cadence
);

-- The HEB product you use for an ingredient. Learned from cart edits.
CREATE TABLE IF NOT EXISTS sku_pref (
  item          TEXT PRIMARY KEY REFERENCES ingredient(item),
  product_id    TEXT NOT NULL,
  sku_id        TEXT,
  name          TEXT,
  pkg_qty       REAL,                      -- package size in pkg_unit
  pkg_unit      TEXT,
  price         REAL,
  confidence    REAL DEFAULT 0.5,          -- rises when you keep it, drops when you swap
  updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- What's on hand. Leftovers from a plan are written here automatically.
CREATE TABLE IF NOT EXISTS pantry (
  item       TEXT PRIMARY KEY,
  qty        REAL,
  unit       TEXT,
  expires_on TEXT,
  updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- A weekly plan and the recipes in it.
CREATE TABLE IF NOT EXISTS plan (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
  score       REAL,
  status      TEXT DEFAULT 'proposed'      -- proposed | approved | carted | done
);
CREATE TABLE IF NOT EXISTS plan_recipe (
  plan_id    INTEGER REFERENCES plan(id) ON DELETE CASCADE,
  recipe_id  TEXT REFERENCES recipe(id),
  PRIMARY KEY (plan_id, recipe_id)
);

-- Feedback after cooking: the main preference signal.
CREATE TABLE IF NOT EXISTS cook_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  recipe_id   TEXT REFERENCES recipe(id),
  plan_id     INTEGER REFERENCES plan(id),
  cooked      INTEGER,                     -- 0 = planned but skipped
  rating      INTEGER,                     -- 1..5
  again       INTEGER,                     -- would make again
  logged_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Every cart change the agent proposed and what you did with it.
CREATE TABLE IF NOT EXISTS cart_event (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_id     INTEGER REFERENCES plan(id),
  item        TEXT,
  product_id  TEXT,
  qty         INTEGER,
  action      TEXT,                        -- proposed | kept | removed | swapped
  swapped_to  TEXT,                        -- product_id you chose instead
  at          TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Something in your pantry that stands in for a recipe ingredient
-- ("better than bouillon" covers "chicken broth"). Kept after the pantry item is
-- used up, so adding it again remembers what it covers.
CREATE TABLE IF NOT EXISTS substitute (
  pantry_item TEXT NOT NULL,
  covers      TEXT NOT NULL,
  PRIMARY KEY (pantry_item, covers)
);

-- "Buy 2 of these this week": your count for one plan, over the planner's.
CREATE TABLE IF NOT EXISTS plan_override (
  plan_id   INTEGER REFERENCES plan(id) ON DELETE CASCADE,
  item      TEXT NOT NULL,
  packages  INTEGER NOT NULL,
  PRIMARY KEY (plan_id, item)
);

-- Your rating for a recipe: one per recipe, a new one replaces it. When you cooked
-- it comes from the plans you ordered (plan.status 'carted'), not from here.
CREATE TABLE IF NOT EXISTS rating (
  recipe_id  TEXT PRIMARY KEY REFERENCES recipe(id),
  stars      INTEGER NOT NULL,             -- 1..5
  again      INTEGER,                      -- would make it again
  rated_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Rough grams per milliliter the model gave for ingredients the planner had no
-- density for (units.KINDS covers most), so cups can be counted against packages
-- sold by weight. Asked once per ingredient.
CREATE TABLE IF NOT EXISTS density (
  item      TEXT PRIMARY KEY,
  g_per_ml  REAL NOT NULL
);

-- Choices made on the Settings page, as JSON (heb_store: the store you shop at).
CREATE TABLE IF NOT EXISTS setting (
  key    TEXT PRIMARY KEY,
  value  TEXT NOT NULL
);
