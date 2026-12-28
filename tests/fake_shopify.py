"""A tiny fake Shopify store for tests: /meta.json, paginated /products.json and a
few failure modes. Use with ``tests.helpers.serve(store.handle)``."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

from tests.helpers import html_response, json_response


def make_product(pid: int, title: str | None = None, *, sizes=("8", "9", "10"), available=True,
                 price="150.00", vendor="Nike", product_type="Sneakers", tags=("mens",), sku=True) -> dict:
    """A products.json product. ``available`` is one bool for every size, or one per size.
    Variant ids are ``pid * 100 + index``."""
    flags = list(available) if isinstance(available, (list, tuple)) else [available] * len(sizes)
    return {
        "id": pid,
        "title": title or f"Air Test {pid}",
        "handle": f"air-test-{pid}",
        "vendor": vendor,
        "product_type": product_type,
        "tags": list(tags),
        "images": [{"src": f"https://cdn.example.com/{pid}.jpg"}],
        "variants": [
            {"id": pid * 100 + i, "title": size, "option1": size, "available": flags[i], "price": price,
             "sku": f"SKU{pid}" if sku else ""}
            for i, size in enumerate(sizes)
        ],
    }


class FakeShopify:
    """State the tests change between checks.

    mode: "ok" | "password" (redirects to /password) | "password401" (answers 401, as Shopify
          does today) | "html" (bot wall page) |
          "429" | "404"
    """

    def __init__(self, products: list[dict] | None = None, name: str | None = "Mock &amp; Co",
                 currency: str | None = "USD"):
        self.products = list(products or [])
        self.name = name          # None makes /meta.json answer 404
        self.currency = currency  # None leaves it out of /meta.json
        self.mode = "ok"
        self.fail_pages: dict[int, list[int]] = {}  # feed page -> statuses to answer first, one per request
        self.requests: list[str] = []   # paths with query string, in order
        self.shopify_headers = True     # False: answer like a site that isn't on Shopify

    def product(self, pid: int) -> dict:
        return next(p for p in self.products if p["id"] == pid)

    def feed_requests(self) -> list[dict]:
        """Query parameters of each products.json request."""
        return [{k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
                for path in self.requests if urlsplit(path).path.endswith("products.json")]

    def handle(self, handler) -> tuple[int, dict, bytes]:
        status, headers, body = self._route(handler)
        if self.shopify_headers:
            headers = {**headers, "X-ShopId": "12345", "Powered-By": "Shopify"}  # like every real Shopify response
        return status, headers, body

    def _route(self, handler) -> tuple[int, dict, bytes]:
        self.requests.append(handler.path)
        parts = urlsplit(handler.path)
        if parts.path == "/meta.json":
            if self.name is None:
                return 404, {"Content-Type": "text/plain"}, b"not found"
            meta = {"name": self.name, "myshopify_domain": "mock.myshopify.com"}
            if self.currency is not None:
                meta["currency"] = self.currency
            return json_response(meta)
        if parts.path == "/password":
            return html_response("<html><body>Opening soon. Enter store password</body></html>")
        if parts.path.startswith("/products/"):  # one product: /products/<handle>.json
            found = [p for p in self.products if parts.path == f"/products/{p['handle']}.json"]
            return json_response({"product": found[0]}) if found else (404, {"Content-Type": "text/plain"}, b"")
        if not parts.path.endswith("products.json"):
            return 404, {"Content-Type": "text/plain"}, b"not found"
        if self.mode == "password":
            return 302, {"Location": "/password"}, b""
        if self.mode == "password401":
            return html_response("<html><body>Opening soon. Enter store password</body></html>", status=401)
        if self.mode == "html":
            return html_response("<html><body>Checking your browser…</body></html>")
        if self.mode == "429":
            return json_response({"errors": "Too many requests"}, status=429, headers={"Retry-After": "7"})
        if self.mode == "404":
            return 404, {"Content-Type": "text/plain"}, b"not found"
        query = parse_qs(parts.query)
        page, limit = int(query["page"][0]), min(int(query["limit"][0]), 250)
        if self.fail_pages.get(page):
            status = self.fail_pages[page].pop(0)
            return json_response({"errors": f"error {status}"}, status=status, headers={"Retry-After": "0"})
        batch = self.products[(page - 1) * limit: page * limit]
        return 200, {"Content-Type": "application/json; charset=utf-8"}, json.dumps({"products": batch}).encode()
