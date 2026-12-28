"""Shopify stores: watches the public ``/products.json`` feed for new products,
new sizes, restocks, price changes and sell-outs.

The feed lists the most recently published products first, so "New products only"
and "First page only" read just page 1 on every check: one request instead of one
per 250 products. "New products only" alerts on new products alone; "First page
only" also alerts on restocks and new sizes (and, when switched on, price changes and
sell-outs) of the products on page 1, but can't see a restock further down the store.

Every Shopify store publishes its catalogue at ``/products.json`` (250 products per
page, whatever ``limit`` you ask for). Variants carry an ``available`` flag and a
price, so changes are found by comparing each check with a saved snapshot. There
are no stock counts in this feed, so low-stock alerts are not possible.
"""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from ..filters import KeywordFilter
from ..http import HttpClient, HttpError, NetworkError
from ..util import host_of, now_ms
from .base import Alert, BaseMonitor, BuyItem, Field, MonitorContext, MonitorError, register

PAGE_SIZE = 250            # Shopify's hard cap per page
MAX_PAGES = 100            # 25,000 products is far beyond any real store
PAGE_RETRIES = 2           # a page after the first that fails (429, timeout, 5xx) is tried again in place
PAGE_RETRY_MIN_WAIT_S = 5.0
STORE_OPEN_LISTED = 10     # products named in the "store is open" alert
MAX_VARIANT_LINES = 30     # sizes listed in one alert before "… +N more"
FIELD_LIMIT = 1024         # Discord's limit for one embed field value
FORGET_MISSING_AFTER_MS = 30 * 24 * 3600 * 1000
# "First page only" remembers products that slid off page 1 (so one that comes back is
# compared with how it was when last seen) up to this many, longest-unseen dropped first.
FIRST_PAGE_REMEMBER_MAX = 10_000
DEFAULT_ENDPOINT = "/products.json"

# Which toggle turns each alert kind on or off.
ALERT_TOGGLES = {
    "new": "alert_new",
    "new_variant": "alert_variant",
    "restock": "alert_restock",
    "price": "alert_price",
    "sold_out": "alert_soldout",
}

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"^(?:(?:{_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{1,59}})"
                      r"|localhost|\d{1,3}(?:\.\d{1,3}){3})$")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_PRODUCT_PATH = re.compile(r"/products/([A-Za-z0-9_%.-]+)/?$")
_ITEM_HINT = "Paste a product link with ?variant= in it, a /cart/<variant id>:1 link, or the variant id alone"
SIZES_LISTED = 30          # sizes named when a product link leaves the choice open


class _StoreLocked(Exception):
    """The store answered with its password page: it isn't open yet (or closed for a drop)."""


def normalize_store_url(raw: str) -> str:
    """Reduce any link on a store (``kith.com``, ``https://www.x.com/products.json?limit=1140``,
    ``x.com/collections/y``) to ``scheme://host``. Raises ValueError for anything else."""
    typed = (raw or "").strip()
    text = typed.lstrip("/")
    if not re.match(r"^[a-z][a-z0-9+.-]*://", text, re.IGNORECASE):
        text = f"https://{text}"
    problem = f"“{typed}” doesn't look like a store address. Paste a link like kith.com or https://kith.com"
    try:
        parts = urlsplit(text)
        port = parts.port
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        raise ValueError(problem) from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise ValueError(f"Store links must start with http:// or https:// (got “{typed}”)")
    if not _HOST_RE.match(host):
        raise ValueError(problem)
    if port and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def normalize_endpoint(raw: str) -> str:
    """Turn what the user typed into a feed path such as ``/collections/new/products.json``.

    Accepts a full link to the feed, a path with or without the leading slash, or a
    collection path without ``/products.json``. Paging parameters are dropped because
    the monitor adds its own."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_ENDPOINT
    if "://" in text:
        parts = urlsplit(text)
    else:
        first, slash, rest = text.lstrip("/").partition("/")
        if not text.startswith("/") and slash and "." in first:
            text = f"/{rest}"  # "kith.com/collections/x/products.json": drop the domain
        parts = urlsplit("/" + text.lstrip("/"))
    path = parts.path or "/"
    if not path.endswith(".json"):
        path = path.rstrip("/") + DEFAULT_ENDPOINT
    if not path.endswith("/products.json"):
        raise ValueError("The product feed must end in products.json, "
                         "e.g. /collections/new-arrivals/products.json")
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if k not in ("limit", "page", "_")])
    return f"{path}?{query}" if query else path


def normalize_buy_item(raw: str, store_url: str) -> str:
    """The one item auto-buy may buy, as a variant id or a link that holds one (kept as a
    link so it stays readable, and so it can't outlive a change of store). Raises
    ValueError unless it names exactly one variant, of this store."""
    typed = (raw or "").strip()
    if re.fullmatch(r"[0-9]{1,20}", typed):
        return typed
    if not typed:
        raise ValueError("Item to buy: paste the link of the exact size you want")
    if "/" not in typed:
        raise ValueError(f"Item to buy: “{typed}” isn't a link or a variant id. {_ITEM_HINT}")
    host, path, query = _split_item_link(typed, store_url)
    cart = re.search(r"/cart/(.*)$", path)
    if cart:
        one = re.fullmatch(r"([0-9]{1,20}):1/?", cart[1])
        if one:
            return f"https://{host}/cart/{one[1]}:1"
        if ":" in cart[1]:
            raise ValueError("Item to buy: auto-buy always buys one of one item, so the cart link must end in "
                             "/cart/<variant id>:1")
        raise ValueError(f"Item to buy: that cart link has no variant id. {_ITEM_HINT}")
    product = _PRODUCT_PATH.search(path)
    variants = [v for k, v in parse_qsl(query, keep_blank_values=True) if k == "variant"]
    if not product:
        raise ValueError(f"Item to buy: that link has no variant id. {_ITEM_HINT}")
    if not variants:
        raise ValueError("Item to buy: that link is for the whole product. Pick a size on the store, then paste "
                         "the link again: it should have ?variant= in it")
    if len(variants) > 1 or not re.fullmatch(r"[0-9]{1,20}", variants[0]):
        raise ValueError(f"Item to buy: the ?variant= in that link isn't one variant id. {_ITEM_HINT}")
    return f"https://{host}/products/{product[1]}?variant={variants[0]}"


def buy_variant_id(item: str) -> str:
    """The variant id in what ``normalize_buy_item`` returned."""
    found = re.search(r"(?:^|/cart/|\?variant=)([0-9]{1,20})(?::1)?$", item or "")
    return found[1] if found else ""


def _split_item_link(typed: str, store_url: str) -> tuple[str, str, str]:
    """(host, path, query) of a link on this store; ValueError if it is on another."""
    link = typed if "://" in typed else f"https://{typed.lstrip('/')}"
    store = host_of(store_url)
    try:
        origin = normalize_store_url(link)
        parts = urlsplit(link)
    except ValueError:
        raise ValueError(f"Item to buy: “{typed}” isn't a link or a variant id. {_ITEM_HINT}") from None
    if host_of(origin) != store:
        raise ValueError(f"Item to buy: that link is on {host_of(origin)}, but this task watches {store}")
    return urlsplit(origin).netloc, parts.path, parts.query


@register
class ShopifyMonitor(BaseMonitor):
    type_id = "shopify"
    name = "Shopify"
    description = "New products, sizes and restocks on any Shopify store"
    color = "#95BF47"
    icon = "bag"
    order = 10
    default_delay_ms = 30_000
    min_delay_ms = 1_000
    fields = [
        Field("url", "Store URL", kind="url", required=True, multi=True, placeholder="kith.com",
              help="Any link from the store works: only its address is used. "
                   "Put several stores on separate lines to add one task for each."),
        Field("keywords", "Keywords", kind="keywords", placeholder="+dunk, -kids, jordan|yeezy",
              help="Leave empty to watch every product. Separate terms with commas: +word (or just word) "
                   "must appear, -word must not, a|b means either, a+b means both. Matches the title, brand, "
                   "type and tags, also inside longer words (boost finds Ultraboost)."),
        Field("new_only", "New products only (faster)", kind="toggle", default=False,
              help="Checks only the newest 250 products instead of every product in the store: one request "
                   "per check, so it's quicker and less likely to be rate limited. Only new products are "
                   "alerted: no restocks, new sizes, price changes or sold-out alerts."),
        Field("first_page_only", "First page only (faster)", kind="toggle", default=False, disabled_by="new_only",
              help="Also checks only the newest 250 products (one request per check), but alerts on restocks "
                   "and new sizes of those products as well as new products. Restocks further down the "
                   "store, outside the newest 250, are not seen in this mode."),
        Field("alert_new", "New products", kind="toggle", default=True),
        Field("alert_variant", "New sizes/variants", kind="toggle", default=True, disabled_by="new_only"),
        Field("alert_restock", "Restocks", kind="toggle", default=True, disabled_by="new_only"),
        Field("alert_price", "Price changes", kind="toggle", default=False, disabled_by="new_only"),
        Field("alert_soldout", "Sold out", kind="toggle", default=False, disabled_by="new_only"),
        Field("auto_buy", "Auto-buy once", kind="toggle", default=False,
              help="Sends Valor one quick task the first time the item below comes in stock, then locks that item: "
                   "later restocks still alert but never buy, until you reset it in Settings. One quick task can "
                   "start several checkouts, so set Valor to 1 profile and 1 checkout task, with a low-limit card. "
                   "Valor must be open, and this store must be in its list."),
        Field("auto_buy_item", "Item to buy", shown_by="auto_buy",
              placeholder="https://kith.com/products/…?variant=…",
              help="The exact size, always one of it: a product link with ?variant= in it, a cart link that ends in "
                   ":1, or the variant id. A plain product link works if the product has only one size."),
        Field("endpoint", "Product feed", default=DEFAULT_ENDPOINT, placeholder=DEFAULT_ENDPOINT, advanced=True,
              help="Watch a single collection instead of the whole store, "
                   "e.g. /collections/new-arrivals/products.json"),
        Field("ping", "Ping on keyword match", placeholder="<@&ROLE_ID> or @everyone", advanced=True,
              help="Sent with alerts for products that match your + keywords. "
                   "To ping on every alert, use the ping in Settings instead."),
        Field("atc_links", "Add-to-cart links", kind="toggle", default=True, advanced=True,
              help="Each available size in an alert links straight to the cart."),
        Field("max_alerts", "Max alerts per check", kind="number", default=25, min=1, max=100, advanced=True,
              help="Stops a big restock from flooding your channel. Anything over the limit is noted in the log."),
        Field("full_scan_every", "Full scan every N checks", kind="number", default=1, min=1, max=50,
              advanced=True, disabled_by=["new_only", "first_page_only"],
              help="1 loads every page on every check. Higher numbers load only the first page "
                   "(250 products) in between, which is faster and less likely to be rate limited; "
                   "the rest of the store is checked on the full scans."),
        Field("page_delay_ms", "Pause between pages (ms)", kind="number", default=1000, min=0, max=10_000,
              advanced=True, disabled_by=["new_only", "first_page_only"],
              help="Big stores have several pages of products. Pausing between them avoids rate limits."),
        Field("cache_buster", "Bypass the store's cache", kind="toggle", default=False, advanced=True,
              help="Asks for fresh data on every request. Can catch changes a little sooner, "
                   "but makes rate limits (HTTP 429) much more likely."),
    ]

    # --- class-level hooks -----------------------------------------------------------
    @classmethod
    def validate(cls, config: dict) -> dict:
        out = super().validate(config)
        out["url"] = normalize_store_url(out["url"])
        out["endpoint"] = normalize_endpoint(out["endpoint"])
        for key in ("max_alerts", "full_scan_every", "page_delay_ms"):
            out[key] = int(out[key])
        # This one spends money: "false" must not count as on.
        if config.get("auto_buy") not in (None, True, False):
            raise ValueError("Auto-buy once must be true or false")
        if out["auto_buy"]:
            out["auto_buy_item"] = normalize_buy_item(out["auto_buy_item"], out["url"])
        return out

    @classmethod
    def prepare(cls, config: dict, http: HttpClient) -> dict:
        """A plain product link as the item to buy: look up its sizes. Fine if it has only
        one; otherwise the user must choose."""
        typed = str(config.get("auto_buy_item") or "").strip()
        if config.get("auto_buy") is not True or "/" not in typed:
            return config
        base = normalize_store_url(str(config.get("url") or ""))
        _, path, query = _split_item_link(typed, base)
        product = _PRODUCT_PATH.search(path)
        if not product or any(k == "variant" for k, _ in parse_qsl(query, keep_blank_values=True)):
            return config  # validate() deals with it
        try:
            resp = http.get(f"{base}/products/{product[1]}.json")
            data = resp.json() if resp.status == 200 else None
        except (HttpError, NetworkError, ValueError):
            data = None
        found = data.get("product") if isinstance(data, dict) else None
        variants = _variants(found) if isinstance(found, dict) else []
        if not variants:
            raise ValueError(f"Item to buy: couldn't look that product up on {host_of(base)}. Check the link, or "
                             "paste one with ?variant= in it")
        if len(variants) > 1:
            sizes = ", ".join(f"{_variant_name(v)} = {v['id']}" for v in variants[:SIZES_LISTED])
            more = f", … +{len(variants) - SIZES_LISTED} more" if len(variants) > SIZES_LISTED else ""
            raise ValueError(f"Item to buy: that product has {len(variants)} sizes. Pick one on the store and paste "
                             f"that link, or paste one of these ids: {sizes}{more}")
        return {**config, "auto_buy_item": f"{base}/products/{product[1]}?variant={variants[0]['id']}"}

    @classmethod
    def target_label(cls, config: dict) -> str:
        url = str(config.get("url") or "")
        try:
            return host_of(normalize_store_url(url))
        except ValueError:
            return url

    # --- running ---------------------------------------------------------------------
    def __init__(self, ctx: MonitorContext):
        super().__init__(ctx)
        # Fall back to field defaults so tasks saved by older versions keep working.
        self.opts = {f.key: self.config.get(f.key, f.default) for f in self.fields}
        self.base = self.opts["url"]
        self.host = host_of(self.base)
        self.keywords = KeywordFilter.parse(self.opts["keywords"])
        self.new_only = bool(self.opts["new_only"])
        # "New products only" wins when both are on: it already reads page 1 alone.
        self.first_page_only = bool(self.opts["first_page_only"]) and not self.new_only
        self.page_one_only = self.new_only or self.first_page_only  # one request per check
        self._page_one_count = 0      # products on page 1 at the last check (page-1-only status)
        # The ping is for keyword hits; with no + keywords there is nothing to hit.
        self.ping = (self.opts["ping"] or "").strip() if self.keywords.positive else ""
        self._meta_looked_up = False
        self._quick_checks_left = 0   # page-1-only checks before the next full scan
        self._empty_feed_warned = False
        self._page_cap_warned = False
        self._scan_page, self._scan_count = 1, 0  # first-scan progress shown in the status
        self._first_scan_logged = False
        self._locked_logged = False
        # The one variant auto-buy may buy, "" when it is off. Checked again here: tasks.json
        # may have been edited by hand.
        self.buy_id = ""
        if self.opts["auto_buy"] is True:
            try:
                self.buy_id = buy_variant_id(normalize_buy_item(str(self.opts["auto_buy_item"] or ""), self.base))
            except ValueError as exc:
                self.log(f"Auto-buy is off for this task. {exc}", "error")
        self._to_buy: BuyItem | None = None  # found by _diff, reported by _send

    @property
    def store_name(self) -> str:
        return self.state.get("name") or self.host

    def setup(self) -> None:
        if self.new_only:
            self.log("New products only: checking the newest 250 products each time. Restocks, new sizes, "
                     "price changes and sold-out alerts are off for this task.")
        elif self.first_page_only:
            self.log("First page only: checking the newest 250 products each time, for new products, restocks "
                     "and new sizes among them. Restocks of products further down the store are not seen.")
        if (self.opts["ping"] or "").strip() and not self.keywords.positive:
            self.log("The keyword ping is only sent for products matching a + keyword, and this task "
                     "has none. Add keywords, or set a ping for every alert in Settings.", "warning")

    def check(self) -> None:
        if ("name" not in self.state or "currency" not in self.state) and not self._meta_looked_up:
            self._read_store_meta()

        # New products only / first page only: page 1 every time, the first check included.
        full_scan = not self.page_one_only and (not self.state.get("seeded") or self._quick_checks_left <= 0)
        try:
            products, complete = self._fetch_products(full_scan)
        except _StoreLocked:
            self._wait_for_opening()
            return  # not a failure: the store simply isn't open, so keep checking at the normal pace
        except (HttpError, NetworkError, MonitorError) as exc:
            self._report_partial(getattr(exc, "partial", None))
            raise
        if full_scan:
            self._quick_checks_left = self.opts["full_scan_every"] - 1
        else:
            self._quick_checks_left -= 1

        known: dict = self.state.setdefault("products", {})
        if not products and known:
            self._skip_empty_feed(len(known))
            return
        if self._empty_feed_warned:
            self._empty_feed_warned = False
            self.log(f"{self.store_name} is listing products again")

        if self.state.pop("password_up", False):
            self._announce_opening(products)
            if not self.state.get("seeded") and self.keywords.positive:
                # Added while the store was locked: what matches the + keywords at opening is the drop.
                self.state["seeded"] = True
        if not self.state.get("seeded"):
            self._seed(products)
            return

        alerts = self._diff(products, known, complete)
        self._send(alerts)
        self.ctx.save_state()
        self._show_status()

    # --- store name and currency ----------------------------------------------------------
    def _read_store_meta(self) -> None:
        """Read the shop's display name and currency from /meta.json, once per run. They
        are saved in the task's state so restarts don't ask again; if it fails, the domain
        is shown (prices in $) and the next start tries again."""
        self._meta_looked_up = True
        try:
            resp = self.http.get(f"{self.base}/meta.json")
            data = resp.json() if resp.status == 200 else None
        except (NetworkError, ValueError):
            data = None
        if not isinstance(data, dict):
            data = {}
        currency = str(data.get("currency") or "").strip().upper()
        if _CURRENCY_RE.match(currency):
            self.state["currency"] = currency
            self.ctx.save_state()
        if "name" in self.state:
            return
        name = html.unescape(str(data.get("name") or "")).strip()
        if name:
            self.state["name"] = name
            self.ctx.save_state()
            self.log(f"Store name: {name}")
        else:
            self.log(f"Couldn't read the store name from {self.host}/meta.json, showing the domain instead")

    # --- fetching --------------------------------------------------------------------
    def _fetch_products(self, full_scan: bool) -> tuple[dict[str, dict], bool]:
        """Load the product feed page by page, merged by product id.

        A quick check (``full_scan=False``) loads only page 1. Returns the products and
        whether the whole catalogue was read (the last page loaded was not full)."""
        products: dict[str, dict] = {}
        last_page = MAX_PAGES if full_scan else 1
        first_scan = not self.state.get("seeded")
        for page in range(1, last_page + 1):
            if page > 1:
                self.ctx.sleep(self.opts["page_delay_ms"] / 1000)
            if first_scan:  # big stores take minutes: show that it is working, not stuck
                if page == 1 and not self._first_scan_logged:
                    self._first_scan_logged = True
                    if self.new_only:
                        self.log("First scan: recording the newest products, so later checks only alert on "
                                 "products that weren't there.")
                    elif self.first_page_only:
                        self.log("First scan: recording the newest products, so later checks only alert on "
                                 "new products and changes among them.")
                    else:
                        self.log("First scan: recording every product, so later checks only alert on changes. "
                                 "Big stores take a few minutes.")
                self._scan_page, self._scan_count = page, len(products)
                self.ctx.set_status(self._first_scan_status())
            try:
                batch = self._fetch_page(page) if page == 1 else self._fetch_later_page(page)
            except (HttpError, NetworkError, MonitorError) as exc:
                exc.partial = products  # what loaded before it failed: page 1 has the newest products
                raise
            for product in batch:
                if isinstance(product, dict) and product.get("id") is not None:
                    products[str(product["id"])] = product
            if page == 1:
                self._page_one_count = len(products)
            if len(batch) < PAGE_SIZE:
                return products, True
        if full_scan and not self._page_cap_warned:
            self._page_cap_warned = True
            self.log(f"Stopped after {MAX_PAGES} pages ({len(products):,} products): the oldest products "
                     "beyond that are not watched. For a store this big, set Advanced → Product feed to one "
                     "collection (e.g. /collections/sneakers/products.json), or raise \"Full scan every N "
                     "checks\" so most checks only read the newest page.", "warning")
        return products, False

    def _first_scan_status(self) -> str:
        text = f"First scan: reading {self.store_name}'s products · page {self._scan_page}"
        return text + (f" · {self._scan_count:,} so far" if self._scan_count else "")

    def _fetch_later_page(self, page: int) -> list:
        """A page after the first. One that is throttled or fails on the way is tried again
        in place: starting the whole scan over from page 1 would only hit the limit again."""
        retries = 0
        while True:
            try:
                return self._fetch_page(page)
            except (HttpError, NetworkError) as exc:
                retryable = not isinstance(exc, HttpError) or exc.status in (429, 430) or exc.status >= 500
                if not retryable or retries >= PAGE_RETRIES:
                    raise
                retries += 1
                if len(self.http.rotator) > 1:
                    wait = 1.0  # the next request goes out through another proxy
                else:
                    asked = getattr(exc, "retry_after", None)  # Retry-After, when the store sent one
                    wait = min(60.0, max(asked + 0.5 if asked else 0, 2 * self.opts["page_delay_ms"] / 1000,
                                         PAGE_RETRY_MIN_WAIT_S))
                self.log(f"Page {page} of {self.store_name}: {exc}. Trying that page again in {wait:.0f}s")
                self.ctx.set_status(f"{self.store_name} is slowing down requests · retrying page {page} "
                                    f"in {wait:.0f}s")
                self.ctx.sleep(wait)

    def _fetch_page(self, page: int) -> list:
        params: dict = {"limit": PAGE_SIZE, "page": page}
        if self.opts["cache_buster"]:
            params["_"] = now_ms()
        endpoint = self.opts["endpoint"]
        resp = self.http.get(self.base + endpoint, params=params)
        if urlsplit(resp.url).path.rstrip("/").endswith("/password") or _password_protected(resp):
            raise _StoreLocked()
        if resp.status == 404:
            raise MonitorError(f"{self.host}{urlsplit(endpoint).path} returned 404 — this isn't a Shopify "
                               "store, or its product feed is disabled")
        shopify = _served_by_shopify(resp)
        if not shopify and 400 <= resp.status < 500 and resp.status not in (401, 403, 429, 430):
            raise MonitorError(_not_shopify_message(self.host, resp))
        resp.raise_for_status()  # 429/430 become RateLimited: the engine backs off or rotates proxy
        try:
            data = resp.json()
        except ValueError:
            data = None
        batch = data.get("products") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            if not shopify:
                raise MonitorError(f"{self.host} sent a web page instead of product data, and it doesn't look "
                                   "like a Shopify store. Check the store address; if it's right, the store "
                                   "may be showing a bot check: try proxies or a longer delay.")
            raise MonitorError(f"{self.host} sent a web page instead of product data. The store may be "
                               "password protected or showing a bot check; try proxies or a longer delay.")
        return batch

    # --- password page ------------------------------------------------------------------
    def _wait_for_opening(self) -> None:
        if not self.state.get("password_up"):
            self.state["password_up"] = True
            self.ctx.save_state()
        if not self._locked_logged:
            self._locked_logged = True
            self.log(f"{self.store_name} is on its password page. You'll get an alert when it opens.")
        self.ctx.set_status(f"{self.store_name}: password page up · waiting for it to open")

    def _announce_opening(self, products: dict[str, dict]) -> None:
        """The password page came down: say so once, with the newest products it opened with."""
        self._locked_logged = False
        self.log(f"{self.store_name} is open: its password page is gone")
        alert = Alert(kind="available", title=f"{self.store_name} is open (password page removed)",
                      url=self.base, store=self.store_name, key="store-open", content=self.ping)
        listed = [p for p in products.values() if self.keywords.matches(*_haystack(p))]
        listed.sort(key=lambda p: str(p.get("published_at") or ""), reverse=True)
        lines = [f"[{_link_text(p.get('title') or 'Untitled')}]({self.base}/products/{p.get('handle') or ''})"
                 for p in listed[:STORE_OPEN_LISTED]]
        if len(listed) > STORE_OPEN_LISTED:
            lines.append(f"… +{len(listed) - STORE_OPEN_LISTED} more")
        alert.add_field("Products live", f"{len(products):,}")
        _add_line_fields(alert, "Newest" if self.keywords.empty else "Newest matching", lines)
        alert.add_link("Store", self.base)
        alert.add_link("Cart", f"{self.base}/cart")
        self.alert(alert)

    def _report_partial(self, partial: dict[str, dict] | None) -> None:
        """A later page failed for good: still report what changed on the pages that loaded,
        since page 1 is where new products appear. The first scan must be complete, though."""
        if partial and self.state.get("seeded") and not self.state.get("password_up"):
            self._send(self._diff(partial, self.state["products"], complete=False))
            self.ctx.save_state()

    # --- comparing ------------------------------------------------------------------
    def _skip_empty_feed(self, known_count: int) -> None:
        """A store that suddenly lists nothing is down or blocking us: keep the saved
        products instead of treating the whole catalogue as new later."""
        self.ctx.set_status(f"{self.store_name} returned no products, skipping (store down or blocking?)")
        if not self._empty_feed_warned:
            self._empty_feed_warned = True
            self.log(f"{self.store_name} returned 0 products but had {known_count:,} before. Skipping "
                     "these checks until products are back (store down or blocking us?)", "warning")

    def _seed(self, products: dict[str, dict]) -> None:
        """First check: remember the catalogue without alerting."""
        now = now_ms()
        self.state["products"] = {pid: _snapshot(p, now) for pid, p in products.items()}
        self.state["seeded"] = True
        self.ctx.save_state()
        if products and self.new_only:
            self.log(f"Recorded the newest {_plural(len(products), 'product')} — watching for new ones")
        elif products and self.first_page_only:
            self.log(f"Recorded the newest {_plural(len(products), 'product')} — watching them for changes "
                     "and for new products")
        elif products:
            self.log(f"Seeded {_plural(len(products), 'product')} — watching for changes")
        else:
            self.log(f"{self.store_name} has no products listed yet — anything that appears will be alerted")
        if self.buy_id:
            self._explain_buy(products)
        self._show_status()

    def _explain_buy(self, products: dict[str, dict]) -> None:
        """After the first check, which never buys: say what auto-buy is waiting for."""
        for product in products.values():
            variant = next((v for v in _variants(product) if str(v["id"]) == self.buy_id), None)
            if variant is None:
                continue
            label = self._buy_item(product, variant).label
            if not self.keywords.matches(*_haystack(product)):
                self.log(f"Auto-buy will never buy {label}: it doesn't match this task's keywords", "warning")
            elif variant.get("available"):
                self.log(f"Auto-buy: {label} was already in stock on the first check, so nothing was bought. "
                         "It buys the next time this item sells out and comes back.", "warning")
            else:
                self.log(f"Auto-buy: {label} is sold out now. It buys one when it comes in stock.")
            return
        where = "the newest 250 products" if self.page_one_only else "the store's product list"
        self.log(f"Auto-buy: variant {self.buy_id} isn't in {where} now. It buys one if it appears there in stock. "
                 "If the product is on the store already, check the item in the task's settings.", "warning")

    def _buy_item(self, product: dict, variant: dict) -> BuyItem:
        return BuyItem(host=urlsplit(self.base).netloc, variant_id=self.buy_id,
                       title=str(product.get("title") or "Untitled"), size=_variant_name(variant),
                       url=f"{self.base}/products/{product.get('handle') or ''}?variant={self.buy_id}",
                       image=_product_image(product),
                       price=_money(_price(variant.get("price")), self.state.get("currency")))

    def _note_buy(self, kind: str, product: dict, details: list) -> None:
        """A change that is being alerted: is it the chosen item coming in stock?"""
        fresh = {"new": _variants(product), "new_variant": details, "restock": details}.get(kind, [])
        for v in fresh:
            if str(v["id"]) == self.buy_id and v.get("available") is True:
                self._to_buy = self._buy_item(product, v)

    def _diff(self, products: dict[str, dict], known: dict, complete: bool) -> list[Alert]:
        """Compare fetched products with the saved snapshots, update the snapshots and
        return the alerts to send."""
        now = now_ms()
        alerts: list[Alert] = []
        self._to_buy = None
        for pid, product in products.items():
            changes = [(kind, details) for kind, details in _changes(known.get(pid), product)
                       if self.opts[ALERT_TOGGLES[kind]] and (kind == "new" or not self.new_only)]
            if changes and self.keywords.matches(*_haystack(product)):
                alerts.extend(self._build_alert(kind, product, details) for kind, details in changes)
                if self.buy_id:
                    for kind, details in changes:
                        self._note_buy(kind, product, details)
            known[pid] = _snapshot(product, now)
        if self.first_page_only:
            _remember_off_page(products, known)
        elif complete:
            # Keep products that dropped out of the feed for a while, so a product that is
            # unpublished and republished (or skipped by a shifting page) is not "new" again.
            for pid in [pid for pid in known if pid not in products]:
                missing_since = known[pid].setdefault("missing_since", now)
                if now - missing_since > FORGET_MISSING_AFTER_MS:
                    del known[pid]
        elif self.new_only:
            # Products that slid off page 1 are kept for a while (so one pushed back up by a
            # removal isn't new again right away), then forgotten so the saved list stays small.
            for pid in [pid for pid, snap in known.items()
                        if now - snap.get("last_seen_ms", now) > FORGET_MISSING_AFTER_MS]:
                del known[pid]
        return alerts

    def _send(self, alerts: list[Alert]) -> None:
        limit = self.opts["max_alerts"]
        for alert in alerts[:limit]:
            self.alert(alert)
        if len(alerts) > limit:
            skipped = len(alerts) - limit
            self.log(f"{len(alerts)} changes found in one check: sent the first {limit} and skipped "
                     f"{skipped}. Raise “Max alerts per check” to see more.", "warning")
        if self._to_buy is not None:  # even if its alert was over the limit
            item, self._to_buy = self._to_buy, None
            self.ctx.auto_buy(item)

    def _show_status(self) -> None:
        if self.new_only:
            self.ctx.set_status(f"Watching {self.store_name} for new products · newest "
                                f"{self._page_one_count:,} checked each time")
            return
        if self.first_page_only:
            self.ctx.set_status(f"Watching {self.store_name} for new products and restocks · newest "
                                f"{self._page_one_count:,} checked each time")
            return
        listed = sum(1 for snap in self.state.get("products", {}).values() if "missing_since" not in snap)
        self.ctx.set_status(f"Watching {_plural(listed, 'product')} on {self.store_name}")

    # --- alerts ----------------------------------------------------------------------
    def _build_alert(self, kind: str, product: dict, details: list) -> Alert:
        variants = _variants(product)
        available = [v for v in variants if v.get("available")]
        url = f"{self.base}/products/{product.get('handle') or ''}"
        currency = self.state.get("currency")
        alert = Alert(kind=kind, title=product.get("title") or "Untitled", url=url, image=_product_image(product),
                      price=_price_range(variants, currency), store=self.store_name,
                      key=f"{product['id']}:{kind}", content=self.ping)
        alert.add_field("Stock", f"{len(available)}/{len(variants)} variants available")
        alert.add_field("Brand", str(product.get("vendor") or "")[:FIELD_LIMIT])
        if kind == "price":
            lines = [f"{_variant_name(v)}: ~~{_money(old, currency)}~~ -> "
                     f"**{_money(_price(v.get('price')), currency)}**" for v, old in details]
            _add_line_fields(alert, "Price Changes", _cap_lines(lines))
        elif kind == "new":
            heading = "Available" if available else "Sizes (all sold out)"
            _add_line_fields(alert, heading, self._variant_lines(available or variants))
        elif kind in ("new_variant", "restock"):
            heading = "Added" if kind == "new_variant" else "Restocked"
            _add_line_fields(alert, heading, self._variant_lines(details))
        skus = sorted({str(v["sku"]) for v in variants if v.get("sku")})
        if 1 <= len(skus) <= 3:
            alert.add_field("SKU", ", ".join(skus)[:FIELD_LIMIT])
        alert.add_link("Product", url)
        alert.add_link("Cart", f"{self.base}/cart")
        alert.add_link("Checkout", f"{self.base}/checkout")
        return alert

    def _variant_lines(self, variants: list[dict]) -> list[str]:
        """One line per size: an add-to-cart link when available, struck "OOS" when not."""
        lines = []
        for v in variants:
            name = _variant_name(v)
            if not v.get("available"):
                lines.append(f"{name} ~~OOS~~")
            elif self.opts["atc_links"]:
                lines.append(f"[{name}]({self.base}/cart/{v['id']}:1)")
            else:
                lines.append(name)
        return _cap_lines(lines)


# --- helpers (pure functions on products.json data) -----------------------------------
def _variants(product: dict) -> list[dict]:
    return [v for v in product.get("variants") or [] if isinstance(v, dict) and v.get("id") is not None]


def _variant_name(variant: dict) -> str:
    name = str(variant.get("title") or variant.get("option1") or variant.get("id"))
    return "One Size" if name == "Default Title" else name


def _price(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _money(value: float | None, currency: str | None = None) -> str:
    """``$120.00`` for US dollars (or an unknown currency), ``GBP 120.00`` for any other."""
    if value is None:
        return "?"
    amount = f"{value:,.2f}"
    return f"${amount}" if currency in (None, "", "USD") else f"{currency} {amount}"


def _price_range(variants: list[dict], currency: str | None = None) -> str:
    prices = sorted({p for p in (_price(v.get("price")) for v in variants) if p is not None})
    if not prices:
        return ""
    if len(prices) == 1:
        return _money(prices[0], currency)
    return f"{_money(prices[0], currency)} – {_money(prices[-1], currency)}"


def _link_text(text: str) -> str:
    """Text that can sit inside a Markdown link's [brackets]."""
    return str(text).replace("[", "(").replace("]", ")")


def _product_image(product: dict) -> str:
    images = product.get("images") or []
    if images and isinstance(images[0], dict) and images[0].get("src"):
        return str(images[0]["src"])
    for v in _variants(product):
        featured = v.get("featured_image")
        if isinstance(featured, dict) and featured.get("src"):
            return str(featured["src"])
    return ""


_SHOPIFY_HEADERS = ("x-shopid", "x-sorting-hat-shopid", "x-shopify-stage", "x-shardid")


def _served_by_shopify(resp) -> bool:
    """Shopify marks its responses (also error pages) with its own headers."""
    headers = resp.headers
    return any(h in headers for h in _SHOPIFY_HEADERS) or "shopify" in headers.get("powered-by", "").lower()


def _password_protected(resp) -> bool:
    """Shopify answers the product feed of a store behind its password page with HTTP 401
    (older stores redirect to /password instead, which the caller checks)."""
    if resp.status != 401:
        return False
    return _served_by_shopify(resp) or "password" in resp.text.lower()


def _not_shopify_message(host: str, resp) -> str:
    parked = "parking" in resp.headers.get("server", "").lower()
    what = "looks like a parked domain, not a shop" if parked else "doesn't look like a Shopify store"
    return (f"{host} answered HTTP {resp.status} and {what}. Check the store address: "
            "a missing hyphen or a different domain is the usual cause (open the store in your "
            "browser and copy the address from there).")


def _haystack(product: dict) -> list[str]:
    """The text keywords are matched against."""
    tags = product.get("tags") or ""
    if isinstance(tags, list):
        tags = " ".join(str(t) for t in tags)
    return [str(product.get(k) or "") for k in ("title", "handle", "vendor", "product_type")] + [str(tags)]


def _snapshot(product: dict, now: int) -> dict:
    """What is saved per product between checks."""
    return {
        "title": product.get("title") or "",
        "handle": product.get("handle") or "",
        "vendor": product.get("vendor") or "",
        "image": _product_image(product),
        "variants": {
            str(v["id"]): {"title": _variant_name(v), "available": bool(v.get("available")),
                           "price": _price(v.get("price"))}
            for v in _variants(product)
        },
        "last_seen_ms": now,
    }


def _remember_off_page(products: dict[str, dict], known: dict) -> None:
    """First page only: keep products that slid off page 1, so one that comes back is
    compared with how it was when last seen (not alerted as new, and a restock only if
    it really changed). Off page 1 they keep only what that comparison needs; beyond
    FIRST_PAGE_REMEMBER_MAX the longest-unseen are forgotten, which bounds the saved state."""
    for pid, snap in known.items():
        if pid not in products and "title" in snap:
            known[pid] = {
                "variants": {vid: {"available": v.get("available"), "price": v.get("price")}
                             for vid, v in (snap.get("variants") or {}).items()},
                "last_seen_ms": snap.get("last_seen_ms", 0),
            }
    extra = len(known) - FIRST_PAGE_REMEMBER_MAX
    if extra > 0:
        off_page = sorted((pid for pid in known if pid not in products), key=lambda pid: known[pid]["last_seen_ms"])
        for pid in off_page[:extra]:
            del known[pid]


def _changes(old: dict | None, product: dict) -> list[tuple[str, list]]:
    """What changed since the saved snapshot, as ``[(alert kind, details)]``.

    ``details`` is the list of variants for new_variant / restock, and
    ``[(variant, old price)]`` for price. A product can have several changes at once."""
    if old is None:
        return [("new", [])]
    before = old.get("variants") or {}
    variants = _variants(product)
    added, restocked, repriced = [], [], []
    for v in variants:
        prev = before.get(str(v["id"]))
        if prev is None:
            added.append(v)
            continue
        if v.get("available") and not prev.get("available"):
            restocked.append(v)
        old_price, new_price = prev.get("price"), _price(v.get("price"))
        # Compared as numbers, so "150.0" vs "150.00" is not a change.
        if old_price is not None and new_price is not None and abs(new_price - old_price) >= 0.005:
            repriced.append((v, old_price))
    changes: list[tuple[str, list]] = []
    if added:
        changes.append(("new_variant", added))
    if restocked:
        changes.append(("restock", restocked))
    if repriced:
        changes.append(("price", repriced))
    was_available = any(snap.get("available") for snap in before.values())
    if was_available and not any(v.get("available") for v in variants):
        changes.append(("sold_out", []))
    return changes


def _cap_lines(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_VARIANT_LINES:
        return lines
    return lines[:MAX_VARIANT_LINES] + [f"… +{len(lines) - MAX_VARIANT_LINES} more"]


def _add_line_fields(alert: Alert, name: str, lines: list[str]) -> None:
    """Add lines as one field, continuing into more fields when they pass Discord's
    1024-character limit. Continuations are named with a zero-width space because
    Discord rejects empty field names."""
    chunk = ""
    for line in lines:
        line = line[:FIELD_LIMIT]
        if chunk and len(chunk) + 1 + len(line) > FIELD_LIMIT:
            alert.add_field(name, chunk, inline=False)
            name, chunk = "​", ""
        chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        alert.add_field(name, chunk, inline=False)


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"
