"""Headless browser rendering. Skipped automatically when Playwright or Chromium isn't installed."""

import pytest

from pipeline.config import Settings
from pipeline.parsing import parse_html, parse_price

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def browser_fetcher():
    from pipeline.fetchers import BrowserFetcher

    try:
        fetcher = BrowserFetcher(Settings(fetch_backoff_base=0, fetch_backoff_max=0, fetch_timeout=15))
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"Chromium not available: {exc}")
    yield fetcher
    fetcher.close()


def test_browser_renders_javascript_price(site, browser_fetcher):
    url = f"{site.base_url}/product/p23-impact-driver"
    result = browser_fetcher.get(url)
    parsed = parse_html(result.content)
    assert result.rendered_with == "browser"
    assert parsed.js_rendered_hint is False
    assert str(parse_price(parsed.price_text)[0]) == "149.00"


def test_browser_follows_the_same_retry_policy(site, browser_fetcher):
    result = browser_fetcher.get(f"{site.base_url}/product/p07-angle-grinder-4-5")
    assert result.status == 200
    assert browser_fetcher.retries == 2
