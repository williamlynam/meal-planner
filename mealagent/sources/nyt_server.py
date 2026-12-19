"""Run the nyt-cooking-mcp server with one addition: the recipe's photo.

NYT's recipe data includes it, but the server leaves it out of get_recipe. Reading
it from the recipe's web page instead stopped working when NYT began refusing plain
page requests (403).
"""
from nyt_cooking_mcp import extract
from nyt_cooking_mcp.server import main


def photo(payload: dict) -> str | None:
    """The wide crop, which fits the recipe cards, else whichever there is."""
    image = payload.get("image")
    crops = image.get("crops") if isinstance(image, dict) else None
    urls = [c["url"] for c in crops or [] if isinstance(c, dict) and c.get("url")]
    return next((u for u in urls if "ThreeByTwo" in u), urls[0] if urls else None)


_recipe = extract.recipe


def _recipe_with_photo(payload: dict) -> dict:
    return {**_recipe(payload), "image": photo(payload)}


extract.recipe = _recipe_with_photo

if __name__ == "__main__":
    main()
