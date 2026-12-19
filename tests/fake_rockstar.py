"""A small stand-in for store.rockstargames.com, served on 127.0.0.1 by ``tests.helpers.serve``.

It answers like the real Next.js site: the homepage carries ``buildId`` in
``__NEXT_DATA__``, ``/_next/data/<buildId>/<locale>/<path>.json`` returns
``{"pageProps": {"page": <Contentful tree>, "skus": {itemId: [sku, ...]}}}`` (404 for an
old buildId or an unknown page) and ``/sitemap.xml`` lists the product pages.

SKUs live in one place (``FakeRockstar.skus``), so changing one shows up on every page
that lists its item, as on the real store.
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler

UNLIMITED = 2_147_483_647
BOX_ART = "//images.ctfassets.net/h1rqp7q66d54/abc/box.jpg"

_DATA_PATH = re.compile(r"^/_next/data/([^/]+)/([^/]+)/(.+)\.json$")


def make_sku(sku_id: str, item_id: str, title: str, *, stock: int = UNLIMITED, price: float = 29.99,
             physical: bool = True, size: str | None = None, drm: str = "Not Applicable", **extra) -> dict:
    sku = {
        "skuId": sku_id, "itemId": item_id, "itemTitle": title, "itemSkuId": f"{sku_id}-US",
        "country": "US", "currency": "USD", "salePrice": price, "originalPrice": price,
        "drm": drm, "isPhysical": physical, "directFulfillment": physical,
        "merchandiseAttributes": {"size": size} if size else None,
        "visible": True, "purchasable": True, "purchaseState": 1, "maxQuantity": 4,
        "boxArt": BOX_ART, "stockAvailable": stock if physical else -1, "releaseDate": None,
        "externalSiteLink": "" if physical else "https://store.playstation.com/x",
    }
    sku.update(extra)
    return sku


def merch_card(item_id: str, slug: str) -> dict:
    """How a collection page links one merch product."""
    return {"__typename": "MerchandiseProductDetailPage", "sys": {"id": f"pdp-{slug}"}, "palette": "dark",
            "slug": slug, "item": {"sys": {"id": item_id}}}


def gta_vi_card(game_item: str, disc_item: str) -> dict:
    """A game page whose physical discs are nested inside its editions, not its main item."""
    return {
        "__typename": "ProductDetailPage", "sys": {"id": "pdp-gta-vi"}, "slug": "buy-gta-vi",
        "item": {"sys": {"id": game_item}},
        "editionsCollection": {"items": [{
            "__typename": "GameEdition", "sys": {"id": "edition-standard"}, "title": "Standard Edition",
            "physicalCollection": {"items": [{"__typename": "PhysicalEdition", "sys": {"id": disc_item}}]},
        }]},
    }


def collection_tree(cards: list[dict]) -> dict:
    return {"__typename": "CollectionPage", "sys": {"id": "collection"}, "layoutCollection": {"items": [
        {"__typename": "HeroBanner", "sys": {"id": "hero"}, "title": "New Arrivals"},
        {"__typename": "MerchGrid", "sys": {"id": "grid"}, "merchProductsCollection": {"items": cards}},
    ]}}


def merch_page_tree(item_id: str, slug: str, title: str) -> dict:
    return {"__typename": "MerchandiseProductDetailPage", "sys": {"id": f"pdp-{slug}"}, "slug": slug,
            "item": {"sys": {"id": item_id}, "title": title}}


class FakeRockstar:
    def __init__(self) -> None:
        self.base = ""                       # set once the server is up
        self.build_id = "build-1"
        self.skus: dict[str, dict] = {}      # skuId -> sku (the one copy every page shows)
        self.collections: dict[str, dict] = {}  # slug -> {"page": tree, "items": [itemId]}
        self.pages: dict[str, dict] = {}     # "merchandise/<slug>" -> {"page": tree, "items": [itemId]}
        self.sitemap: list[str] = []         # product page paths listed in sitemap.xml
        # page path -> skuId -> fields that page shows differently, as when the store's
        # pages disagree for a moment (a unit going in and out of someone's cart).
        self.page_overrides: dict[str, dict[str, dict]] = {}
        self.fail: dict[str, list[int]] = {}  # request path -> statuses to answer first, one per request
        self.requests: list[str] = []        # request paths, in order

    # --- building the catalogue -----------------------------------------------------
    def add_sku(self, sku_id: str, item_id: str, title: str, **kwargs) -> dict:
        self.skus[sku_id] = make_sku(sku_id, item_id, title, **kwargs)
        return self.skus[sku_id]

    def add_collection(self, slug: str, cards: list[dict], items: list[str]) -> None:
        cards, items = list(cards), list(items)
        # The tree holds the same ``cards`` list, so add_to_collection shows up in it.
        self.collections[slug] = {"page": collection_tree(cards), "items": items, "cards": cards}

    def add_to_collection(self, slug: str, card: dict, item_id: str) -> None:
        self.collections[slug]["cards"].append(card)
        self.collections[slug]["items"].append(item_id)

    def add_merch_page(self, slug: str, item_id: str, title: str, *, in_sitemap: bool = True) -> str:
        path = f"merchandise/{slug}"
        self.pages[path] = {"page": merch_page_tree(item_id, slug, title), "items": [item_id]}
        if in_sitemap:
            self.sitemap.append(path)
        return path

    def sku(self, sku_id: str) -> dict:
        return self.skus[sku_id]

    def data_requests(self, path: str) -> int:
        return sum(1 for p in self.requests if p.startswith("/_next/data/") and p.endswith(f"/{path}.json"))

    def homepage_requests(self) -> int:
        return self.requests.count("/")

    # --- serving --------------------------------------------------------------------
    def __call__(self, handler: BaseHTTPRequestHandler) -> tuple[int, dict, bytes]:
        path = handler.path.split("?", 1)[0]
        self.requests.append(path)
        queued = self.fail.get(path)
        if queued:
            status = queued.pop(0)
            return status, {"Content-Type": "text/plain"}, f"error {status}".encode()
        if path == "/":
            return self._html(f'<html><body><div id="__next"></div><script id="__NEXT_DATA__" '
                              f'type="application/json">{{"props":{{}},"page":"/","buildId":"{self.build_id}",'
                              f'"locales":["en","de"],"defaultLocale":"en"}}</script></body></html>')
        if path == "/sitemap.xml":
            return self._sitemap()
        match = _DATA_PATH.match(path)
        if match:
            build_id, _locale, page_path = match.groups()
            entry = self.collections.get(page_path) or self.pages.get(page_path)
            if build_id != self.build_id or entry is None:
                return 404, {"Content-Type": "application/json"}, b'{"notFound":true}'
            return self._json({"pageProps": self._props(entry, self.page_overrides.get(page_path, {})),
                               "__N_SSG": True})
        return 404, {"Content-Type": "text/html"}, b"<h1>404</h1>"

    def _props(self, entry: dict, overrides: dict[str, dict]) -> dict:
        skus: dict[str, list] = {}
        for item_id in entry["items"]:
            found = [{**s, **overrides.get(s["skuId"], {})} for s in self.skus.values() if s["itemId"] == item_id]
            if found:
                skus[item_id] = found
        return {"page": entry["page"], "skus": skus, "profile": None, "appSettings": {}}

    def _sitemap(self) -> tuple[int, dict, bytes]:
        # Like the real one: http:// URLs, translated copies and non-product pages mixed in.
        http_base = self.base.replace("https://", "http://")
        locs = [f"{http_base}/", f"{http_base}/new-arrivals"]
        for path in self.sitemap:
            locs += [f"{http_base}/{path}", f"{http_base}/de/{path}"]
        locs.append("https://elsewhere.example/merchandise/not-this-store")
        body = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        body += "".join(f"<url><loc>{loc}</loc></url>\n" for loc in locs) + "</urlset>\n"
        return 200, {"Content-Type": "application/xml"}, body.encode()

    @staticmethod
    def _json(data: dict) -> tuple[int, dict, bytes]:
        return 200, {"Content-Type": "application/json"}, json.dumps(data).encode()

    @staticmethod
    def _html(text: str) -> tuple[int, dict, bytes]:
        return 200, {"Content-Type": "text/html; charset=utf-8"}, text.encode()
