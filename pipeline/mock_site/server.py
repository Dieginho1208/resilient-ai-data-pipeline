"""Threaded local HTTP server that serves the mock catalog with fault injection.

    with MockSite() as site:
        print(site.base_url)  # http://127.0.0.1:<port>

Fault state (503/429 counters) lives on the instance, so a fresh MockSite
behaves the same every time. Use `faults=False` for a perfectly healthy site.
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import catalog


class _Handler(BaseHTTPRequestHandler):
    server_version = "NorthwindMock/1.0"
    site: MockSite  # set on the subclass

    def log_message(self, format: str, *args: object) -> None:
        return  # keep test output clean

    def _send(self, status: int, body: str, content_type: str = "text/html; charset=utf-8", headers=None) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        site = self.site
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        with site.lock:
            site.hits[path] += 1
            hits = site.hits[path]
        if site.latency:
            time.sleep(site.latency)

        if path in ("/", "/catalog"):
            page = int((parse_qs(parts.query).get("page") or ["1"])[0] or 1)
            body = catalog.render_catalog_page(page)
            return self._send(200, body) if body else self._send(404, "<h1>Not found</h1>")
        if path == "/about":
            return self._send(200, catalog.ABOUT_PAGE)
        if path.startswith("/api/price/"):
            product = catalog.product_by_pid(path.rsplit("/", 1)[-1])
            if not product:
                return self._send(404, json.dumps({"error": "not found"}), "application/json")
            return self._send(200, json.dumps({"display": product.price}), "application/json")
        if path.startswith("/product/"):
            pid = path.split("/", 2)[2]
            product = catalog.product_by_pid(pid)
            if site.faults:
                if pid in catalog.GONE:
                    return self._send(404, "<h1>This product is no longer available</h1>")
                if hits <= catalog.TRANSIENT_503.get(pid, 0):
                    return self._send(503, "<h1>Service temporarily unavailable</h1>")
                if hits <= catalog.RATE_LIMITED.get(pid, 0):
                    return self._send(429, "<h1>Too many requests</h1>", headers={"Retry-After": "1"})
            if product is None:
                return self._send(404, "<h1>Not found</h1>")
            return self._send(200, catalog.render_product(product, site.today))
        return self._send(404, "<h1>Not found</h1>")


class MockSite:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        faults: bool = True,
        latency: float = 0.0,
        today: date | None = None,
    ) -> None:
        self.faults = faults
        self.latency = latency
        self.today = today or date.today()
        self.hits: Counter[str] = Counter()
        self.lock = threading.Lock()
        handler = type("BoundHandler", (_Handler,), {"site": self})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> MockSite:
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="mock-site", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def __enter__(self) -> MockSite:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
