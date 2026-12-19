"""Meal planner: NYT Cooking recipes, HEB groceries."""
__version__ = "0.1.0"

# Settings (.env) first, whatever loads the package: db, llm and the sources read
# them when they're imported, and the desktop app imports those in its own order.
from dotenv import load_dotenv as _load_dotenv

_load_dotenv()
