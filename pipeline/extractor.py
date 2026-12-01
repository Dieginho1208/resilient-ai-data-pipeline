"""Sources: where work items come from and how each one is fetched.

A source does two things:

1. `discover()` walks the source (catalog pages, a folder) and yields stable,
   source-relative locators. Running it twice yields the same locators, which
   is what lets the checkpoint store dedupe on them.
2. `fetch(item)` turns one locator into a `RawDocument`.

`WebCatalogSource` crawls paginated listing pages and follows product links.
`DocumentFolderSource` reads supplier spec sheets and exports from disk
(.html, .txt, .md, .json). Both run against the bundled mock site and sample
documents, so the whole pipeline works offline.
"""

from __future__ import annotations

import hashlib
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .checkpoint import DiscoveredItem, WorkItem
from .fetchers import FetchError, HttpFetcher
from .schemas import RawDocument, SourceType

TRACKING_PARAMS = re.compile(r"^(utm_\w+|gclid|fbclid|mc_cid|mc_eid|ref|sessionid|sid)$", re.IGNORECASE)


class DiscoveryError(Exception):
    """A listing page couldn't be read. Items found before it are still queued."""


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def canonical_locator(url: str, base_url: str) -> str | None:
    """Reduce a URL to a stable locator relative to the source base.

    Drops the fragment and tracking parameters, sorts the rest of the query
    and lowercases the host, so `/product/a?utm_source=x#top` and
    `/product/a` are the same item. Returns None for off-site links.
    """
    absolute = urlsplit(urljoin(base_url, url))
    base = urlsplit(base_url)
    if absolute.scheme not in ("http", "https") or absolute.netloc.lower() != base.netloc.lower():
        return None
    query = sorted((k, v) for k, v in parse_qsl(absolute.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k))
    path = re.sub(r"/{2,}", "/", absolute.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit(("", "", path, urlencode(query), ""))


class Source(ABC):
    source_id: str
    source_type: SourceType

    @abstractmethod
    def discover(self) -> Iterator[DiscoveredItem]: ...

    @abstractmethod
    def fetch(self, item: WorkItem) -> RawDocument: ...

    def describe(self) -> str:
        return self.source_id

    def close(self) -> None:
        return None


class WebCatalogSource(Source):
    source_type = SourceType.WEB

    def __init__(
        self,
        base_url: str,
        fetcher: HttpFetcher,
        source_id: str | None = None,
        start_path: str = "/catalog",
        product_pattern: str = r"^/product/",
        max_pages: int = 200,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.fetcher = fetcher
        self.source_id = source_id or f"web:{urlsplit(self.base_url).netloc.lower()}"
        self.start_path = start_path
        self.product_pattern = re.compile(product_pattern)
        self.max_pages = max_pages

    def describe(self) -> str:
        return f"{self.source_id} ({self.base_url.rstrip('/')}{self.start_path})"

    def discover(self) -> Iterator[DiscoveredItem]:
        seen: set[str] = set()
        page_url: str | None = urljoin(self.base_url, self.start_path.lstrip("/"))
        visited_pages: set[str] = set()
        while page_url and len(visited_pages) < self.max_pages:
            if page_url in visited_pages:
                break  # pagination loop
            visited_pages.add(page_url)
            try:
                page = self.fetcher.get(page_url)
            except FetchError as exc:
                raise DiscoveryError(f"listing page {page_url}: {exc}") from exc
            soup = BeautifulSoup(page.content, "html.parser")
            for link in soup.find_all("a", href=True):
                locator = canonical_locator(link["href"], self.base_url)
                if locator and self.product_pattern.search(locator) and locator not in seen:
                    seen.add(locator)
                    yield DiscoveredItem(locator=locator, source_type=SourceType.WEB)
            nxt = soup.find("a", attrs={"rel": "next"}, href=True)
            page_url = urljoin(page_url, nxt["href"]) if nxt else None

    def fetch(self, item: WorkItem) -> RawDocument:
        url = urljoin(self.base_url, item.locator.lstrip("/"))
        result = self.fetcher.get(url)
        return RawDocument(
            item_key=item.item_key,
            source_type=SourceType.WEB,
            locator=url,
            content=result.content,
            content_type=result.content_type or "text/html",
            http_status=result.status,
            fetched_at=datetime.now(UTC),
            fetch_ms=result.elapsed_ms,
            rendered_with="browser" if result.rendered_with == "browser" else "http",
        )

    def close(self) -> None:
        self.fetcher.close()


class DocumentFolderSource(Source):
    source_type = SourceType.DOCUMENT
    CONTENT_TYPES: ClassVar[dict[str, str]] = {
        ".html": "text/html",
        ".htm": "text/html",
        ".json": "application/json",
        ".txt": "text/plain",
        ".md": "text/plain",
    }

    def __init__(self, folder: str | Path, source_id: str | None = None) -> None:
        self.folder = Path(folder)
        if not self.folder.is_dir():
            raise FileNotFoundError(f"document folder not found: {self.folder}")
        self.source_id = source_id or f"docs:{self.folder.resolve().name}"

    def describe(self) -> str:
        return f"{self.source_id} ({self.folder})"

    def discover(self) -> Iterator[DiscoveredItem]:
        for path in sorted(self.folder.rglob("*")):
            if path.is_file() and path.suffix.lower() in self.CONTENT_TYPES and not path.name.startswith("."):
                yield DiscoveredItem(locator=path.relative_to(self.folder).as_posix(), source_type=SourceType.DOCUMENT)

    def fetch(self, item: WorkItem) -> RawDocument:
        path = (self.folder / item.locator).resolve()
        if self.folder.resolve() not in path.parents:
            raise FetchError(f"{item.locator} is outside the document folder", retryable=False)
        started = time.monotonic()
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError as exc:
            raise FetchError(f"file disappeared: {item.locator}", retryable=False) from exc
        except OSError as exc:
            raise FetchError(f"could not read {item.locator}: {exc.strerror}", retryable=True) from exc
        return RawDocument(
            item_key=item.item_key,
            source_type=SourceType.DOCUMENT,
            locator=path.as_posix(),
            content=content,
            content_type=self.CONTENT_TYPES[path.suffix.lower()],
            fetched_at=datetime.now(UTC),
            fetch_ms=int((time.monotonic() - started) * 1000),
            rendered_with="file",
        )
