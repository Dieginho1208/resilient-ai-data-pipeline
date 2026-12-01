"""HTTP and headless-browser fetchers with retry, backoff and Retry-After support.

Both fetchers share one retry policy:

* 429 and 5xx, timeouts and connection errors are transient: wait and retry
  with exponential backoff plus jitter, honoring `Retry-After` (capped).
* Other 4xx (404, 410, 403...) are permanent: fail fast, no retry.

`BrowserFetcher` drives headless Chromium through Playwright for pages that
build their content with JavaScript. Playwright is optional: install it only
if you need `--renderer browser`.
"""

from __future__ import annotations

import os
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from .config import Settings

TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}

RetryCallback = Callable[[str, int, str, float], None]


class FetchError(Exception):
    def __init__(self, message: str, retryable: bool, status: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class _Transient(Exception):
    def __init__(self, reason: str, retry_after: float | None = None, status: int | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after
        self.status = status


@dataclass(frozen=True)
class FetchResult:
    url: str
    status: int
    content: str
    content_type: str
    elapsed_ms: int
    rendered_with: str


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After is either delta-seconds or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class _RetryingFetcher:
    rendered_with = "http"

    def __init__(
        self,
        settings: Settings,
        sleep: Callable[[float], None] = time.sleep,
        on_retry: RetryCallback | None = None,
    ) -> None:
        self.settings = settings
        self.sleep = sleep
        self.on_retry = on_retry
        self.requests_made = 0
        self.retries = 0
        self._last_request_at = 0.0

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        cap = self.settings.fetch_backoff_max
        if retry_after is not None:
            return min(retry_after, cap)
        base = self.settings.fetch_backoff_base * (2 ** (attempt - 1))
        jitter = random.uniform(0, self.settings.fetch_backoff_base)  # noqa: S311 - jitter, not crypto
        return min(cap, base + jitter)

    def _polite_wait(self) -> None:
        delay = self.settings.request_delay
        if delay <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < delay:
            self.sleep(delay - elapsed)

    def _attempt(self, url: str) -> FetchResult:  # pragma: no cover - overridden
        raise NotImplementedError

    def get(self, url: str) -> FetchResult:
        attempts = self.settings.fetch_max_attempts
        last_reason = ""
        last_status: int | None = None
        for attempt in range(1, attempts + 1):
            self._polite_wait()
            self._last_request_at = time.monotonic()
            self.requests_made += 1
            try:
                return self._attempt(url)
            except _Transient as exc:
                last_reason, last_status = str(exc), exc.status
                if attempt == attempts:
                    break
                delay = self._backoff(attempt, exc.retry_after)
                self.retries += 1
                if self.on_retry:
                    self.on_retry(url, attempt, last_reason, delay)
                self.sleep(delay)
        raise FetchError(f"{last_reason} (gave up after {attempts} attempts)", retryable=True, status=last_status)

    def close(self) -> None:
        return None


class HttpFetcher(_RetryingFetcher):
    rendered_with = "http"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        on_retry: RetryCallback | None = None,
    ) -> None:
        super().__init__(settings, sleep, on_retry)
        self.client = client or httpx.Client(
            timeout=settings.fetch_timeout,
            follow_redirects=True,
            headers={"User-Agent": settings.user_agent, "Accept": "text/html,application/json;q=0.9,*/*;q=0.5"},
        )

    def _attempt(self, url: str) -> FetchResult:
        started = time.monotonic()
        try:
            response = self.client.get(url)
        except httpx.TimeoutException as exc:
            raise _Transient(f"timeout: {exc.__class__.__name__}") from exc
        except httpx.TransportError as exc:
            raise _Transient(f"connection error: {exc.__class__.__name__}") from exc

        status = response.status_code
        if status in TRANSIENT_STATUS:
            raise _Transient(f"HTTP {status}", parse_retry_after(response.headers.get("Retry-After")), status)
        if status >= 400:
            raise FetchError(f"HTTP {status} for {url}", retryable=False, status=status)
        return FetchResult(
            url=str(response.url),
            status=status,
            content=response.text,
            content_type=response.headers.get("Content-Type", "text/html").split(";")[0].strip(),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            rendered_with="http",
        )

    def close(self) -> None:
        self.client.close()


class BrowserFetcher(_RetryingFetcher):
    """Headless Chromium via Playwright. Waits for the network to go idle so
    client-side rendered prices and stock badges are in the DOM."""

    rendered_with = "browser"

    def __init__(
        self,
        settings: Settings,
        sleep: Callable[[float], None] = time.sleep,
        on_retry: RetryCallback | None = None,
        executable_path: str | None = None,
    ) -> None:
        super().__init__(settings, sleep, on_retry)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - depends on optional install
            raise RuntimeError(
                "Browser rendering needs Playwright: pip install playwright && playwright install chromium"
            ) from exc
        self._pw = sync_playwright().start()
        launch_kwargs: dict = {"headless": True}
        path = executable_path or os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        if path:
            launch_kwargs["executable_path"] = path
        self._browser = self._pw.chromium.launch(**launch_kwargs)
        self._context = self._browser.new_context(user_agent=settings.user_agent)

    def _attempt(self, url: str) -> FetchResult:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        started = time.monotonic()
        page = self._context.new_page()
        try:
            response = page.goto(url, wait_until="networkidle", timeout=self.settings.fetch_timeout * 1000)
            status = response.status if response else 0
            if status in TRANSIENT_STATUS:
                raise _Transient(f"HTTP {status}", parse_retry_after(response.headers.get("retry-after")), status)
            if status >= 400:
                raise FetchError(f"HTTP {status} for {url}", retryable=False, status=status)
            content = page.content()
        except PlaywrightTimeout as exc:
            raise _Transient("browser timeout") from exc
        except PlaywrightError as exc:
            raise _Transient(f"browser error: {str(exc).splitlines()[0][:120]}") from exc
        finally:
            page.close()
        return FetchResult(
            url=url,
            status=status,
            content=content,
            content_type="text/html",
            elapsed_ms=int((time.monotonic() - started) * 1000),
            rendered_with="browser",
        )

    def close(self) -> None:
        try:
            self._context.close()
            self._browser.close()
        finally:
            self._pw.stop()
