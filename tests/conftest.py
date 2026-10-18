import pytest


@pytest.fixture(autouse=True)
def no_heb_browser(monkeypatch):
    """Never open the real browser to renew HEB's token during tests."""
    from mealagent.sources import heb
    monkeypatch.setattr(heb, "_renew", lambda: None)
