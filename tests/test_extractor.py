from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from pipeline.checkpoint import WorkItem
from pipeline.config import Settings
from pipeline.extractor import DiscoveryError, DocumentFolderSource, WebCatalogSource
from pipeline.fetchers import FetchError, HttpFetcher, parse_retry_after
from pipeline.mock_site.catalog import PRODUCTS
from pipeline.schemas import ItemStatus, SourceType
from tests.conftest import DOCS_DIR


class SleepRecorder:
    def __init__(self):
        self.calls = []

    def __call__(self, seconds):
        self.calls.append(seconds)


def fetcher_for(settings, sleep=None):
    return HttpFetcher(settings, sleep=sleep or (lambda _s: None))


def work_item(locator, source_type=SourceType.WEB):
    return WorkItem(
        item_key=f"x:{locator}",
        source_id="x",
        source_type=source_type,
        locator=locator,
        position=1,
        status=ItemStatus.PENDING,
        attempts=0,
    )


def test_transient_503_is_retried_until_success(settings, site):
    fetcher = fetcher_for(settings)
    result = fetcher.get(f"{site.base_url}/product/p07-angle-grinder-4-5")
    assert result.status == 200
    assert site.hits["/product/p07-angle-grinder-4-5"] == 3
    assert fetcher.retries == 2


def test_429_honors_retry_after(site):
    settings = Settings(fetch_backoff_base=0.0, fetch_backoff_max=5.0)
    sleep = SleepRecorder()
    retries = []
    fetcher = HttpFetcher(settings, sleep=sleep, on_retry=lambda *args: retries.append(args))
    assert fetcher.get(f"{site.base_url}/product/p12-circular-saw-7-1-4").status == 200
    assert sleep.calls == [1.0]
    assert retries[0][2] == "HTTP 429"


def test_404_fails_fast_and_is_permanent(settings, site):
    fetcher = fetcher_for(settings)
    with pytest.raises(FetchError) as exc:
        fetcher.get(f"{site.base_url}/product/p19-discontinued-level")
    assert exc.value.retryable is False
    assert exc.value.status == 404
    assert fetcher.requests_made == 1


def test_gives_up_after_max_attempts_with_backoff():
    settings = Settings(fetch_max_attempts=4, fetch_backoff_base=0.5, fetch_backoff_max=3.0)
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    sleep = SleepRecorder()
    fetcher = HttpFetcher(settings, client=httpx.Client(transport=transport), sleep=sleep)
    with pytest.raises(FetchError) as exc:
        fetcher.get("http://shop.test/product/a")
    assert exc.value.retryable is True
    assert "gave up after 4 attempts" in str(exc.value)
    assert len(sleep.calls) == 3
    assert sleep.calls[0] < sleep.calls[1] <= sleep.calls[2] <= 3.0  # exponential, capped


def test_connection_errors_are_transient():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("refused", request=request)
        if calls["n"] == 2:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, text="<h1>ok</h1>", headers={"Content-Type": "text/html; charset=utf-8"})

    fetcher = HttpFetcher(
        Settings(fetch_backoff_base=0, fetch_backoff_max=0),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _s: None,
    )
    result = fetcher.get("http://shop.test/x")
    assert (result.status, result.content_type, calls["n"]) == (200, "text/html", 3)


def test_retry_after_formats():
    assert parse_retry_after("7") == 7.0
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert 25 <= parse_retry_after(future) <= 30
    assert parse_retry_after("soon") is None
    assert parse_retry_after(None) is None


def test_discovery_follows_pagination_and_dedupes(settings, site):
    source = WebCatalogSource(site.base_url, fetcher_for(settings), source_id="mock-catalog")
    found = [d.locator for d in source.discover()]
    assert len(found) == len(PRODUCTS) == len(set(found))
    assert found[0] == "/product/p01-cordless-drill-20v"
    assert all(loc.startswith("/product/") for loc in found)  # /about and the external link are skipped
    assert site.hits["/catalog"] == 5  # five listing pages


def test_discovery_error_reports_the_listing_page(settings):
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    fetcher = HttpFetcher(
        settings.with_overrides(fetch_max_attempts=2), client=httpx.Client(transport=transport), sleep=lambda _s: None
    )
    source = WebCatalogSource("http://shop.test", fetcher)
    with pytest.raises(DiscoveryError, match="listing page"):
        list(source.discover())


def test_web_fetch_builds_raw_document(settings, site):
    source = WebCatalogSource(site.base_url, fetcher_for(settings), source_id="mock-catalog")
    raw = source.fetch(work_item("/product/p01-cordless-drill-20v"))
    assert raw.http_status == 200
    assert raw.locator.endswith("/product/p01-cordless-drill-20v")
    assert "VM-DD20" in raw.content


def test_document_folder_source():
    source = DocumentFolderSource(DOCS_DIR)
    found = [d.locator for d in source.discover()]
    assert found == sorted(found)
    assert "voltmax_VM-HD40_spec_sheet.txt" in found
    raw = source.fetch(work_item("northpeak_breakers_export.json", SourceType.DOCUMENT))
    assert raw.content_type == "application/json"
    with pytest.raises(FetchError, match="outside"):
        source.fetch(work_item("../../README.md", SourceType.DOCUMENT))
    with pytest.raises(FileNotFoundError):
        DocumentFolderSource(DOCS_DIR / "nope")
