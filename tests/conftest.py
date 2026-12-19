import pytest


@pytest.fixture(autouse=True)
def no_browser_or_network(monkeypatch, tmp_path):
    """Tests never open the real browser or fetch real pages: no HEB token renewal,
    no recipe photos, no off-screen page loads."""
    from mealagent.sources import heb, heb_session, web_recipe
    monkeypatch.setattr(heb, "_renew", lambda: None)
    monkeypatch.setattr(web_recipe, "page_image", lambda url, use_browser=False: None)

    def no_page(*a, **k):
        raise RuntimeError("tests don't open pages")

    monkeypatch.setattr(heb_session, "page_html", no_page)
    from mealagent import db, units
    real_connect = db.connect                            # never your own database
    monkeypatch.setattr(db, "connect", lambda path=tmp_path / "default.db": real_connect(path))
    monkeypatch.setattr(units, "LEARNED", {})            # densities the model gave, per test
