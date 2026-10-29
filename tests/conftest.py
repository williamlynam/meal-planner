import pytest


@pytest.fixture(autouse=True)
def no_browser_or_network(monkeypatch):
    """Tests never open the real browser or fetch real pages: no HEB token renewal,
    no recipe photos, no off-screen page loads."""
    from mealagent.sources import heb, heb_session, web_recipe
    monkeypatch.setattr(heb, "_renew", lambda: None)
    monkeypatch.setattr(web_recipe, "page_image", lambda url, use_browser=False: None)

    def no_page(*a, **k):
        raise RuntimeError("tests don't open pages")

    monkeypatch.setattr(heb_session, "page_html", no_page)
    from mealagent import units
    monkeypatch.setattr(units, "LEARNED", {})            # densities the model gave, per test
