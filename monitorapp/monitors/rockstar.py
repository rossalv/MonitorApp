"""Rockstar Games Store (store.rockstargames.com): new products, new variants,
restocks, low stock, price changes and new product pages.

How the store works (checked Dec 2026):

* It is a Next.js site. Every page server-renders its products and stock into
  ``pageProps.skus`` = ``{itemId: [sku, ...]}`` (one SKU per size, platform or
  edition), and the same data is served as JSON at
  ``/_next/data/<buildId>/<locale>/<path>.json``. The ``buildId`` comes from the
  homepage's ``__NEXT_DATA__`` and changes on every deploy, which turns those URLs
  into 404s until it is fetched again.
* A handful of collection pages (new-arrivals, grand-theft-auto-vi-collection, ...)
  show most of the physical catalogue, so they are loaded on every check.
* ``sitemap.xml`` lists every product page (``merchandise/<slug>``, ``game/<slug>``).
  It reveals brand-new pages, and the pages no collection shows are visited a few
  per check, in rotation.
* ``stockAvailable``: 0 or less is sold out, 2147483647 is "in stock, not counted",
  anything else is the real number left. Digital SKUs report -1.
* There is no stock API: ``/api/*`` is only analytics, cart and checkout.
"""

from __future__ import annotations

import os
import re
import time
from html import unescape
from typing import Any, ClassVar
from urllib.parse import urlsplit

from ..filters import KeywordFilter
from ..http import NetworkError, Response
from ..util import now_ms
from .base import Alert, BaseMonitor, Field, MonitorContext, MonitorError, register

BASE_URL = "https://store.rockstargames.com"
UNLIMITED = 2_147_483_647          # stockAvailable for "in stock, not counted"
DEFAULT_COLLECTIONS = (
    "new-arrivals",
    "gta-new-arrivals",
    "grand-theft-auto-vi-collection",
    "grand-theft-auto-collection",
    "red-dead-redemption-collection",
    "rockstar-collection",
    "view-all-games",
    "holiday-sale",
)
# The store's locales, so a pasted link like /de/new-arrivals can be cleaned up.
KNOWN_LOCALES = ("en", "ar", "cs", "da", "de", "es", "es-419", "fi", "fr", "fr-CA", "hu", "it", "ja", "ko",
                 "nb", "nl", "pl", "pt", "pt-BR", "ru", "sv", "th", "tr", "vi", "zh-CN", "zh-Hant")
DATA_HEADERS = {"x-nextjs-data": "1", "Accept": "application/json"}
NEW_PAGES_FETCHED_PER_CHECK = 20   # brand-new sitemap pages loaded straight away
MAX_ALERTS_PER_CHECK = 50          # guards the channel if the store's data ever changes shape
PRICE_SUMMARY_AFTER = 10           # more products than this changing price in one check (a sale): one alert
SUMMARY_LISTED = 20                # products named in that one alert
MAX_SKU_LINES = 30                 # sizes/editions listed in one alert before "… +N more"
BASELINE_SITEMAP_TRIES = 3         # checks the baseline waits for the sitemap before finishing without it
PRODUCT_PAGE_TYPES = {"MerchandiseProductDetailPage": "merchandise", "ProductDetailPage": "game"}
# Cart holds: a unit someone has in their cart leaves the stock count and comes back
# when the hold expires, so one last unit can look sold out and restocked every hour.
# A size back with this few units is a cart hold if it was in stock in the last
# CART_HOLD_RECENT_MS, or the pages of one check disagreed about it. One alert is sent;
# more for that size wait until it has gone CART_HOLD_QUIET_MS without flipping.
CART_HOLD_MAX_UNITS = 2
CART_HOLD_RECENT_MS = 2 * 3600_000
CART_HOLD_QUIET_MS = 3600_000
CART_HOLD_NOTE = ("Probably a unit released from someone's cart. More of these for this size are muted "
                  "until it stays put for an hour; a real restock still comes through.")

# Which toggle turns each event on or off. A new sitemap page is sent as kind "new"
# but has its own toggle; a cart hold goes with restocks.
EVENT_TOGGLES = {
    "new": "alert_new",
    "new_variant": "alert_variant",
    "new_page": "alert_new_page",
    "restock": "alert_restock",
    "cart_hold": "alert_restock",
    "low_stock": "alert_low_stock",
    "price": "alert_price",
    "sold_out": "alert_soldout",
}
# SKU alerts that carry a thumbnail; price and sold-out alerts go without, as in the
# original monitor. New-product alerts always have one.
SKU_IMAGE_KINDS = {"new_variant", "restock", "cart_hold", "low_stock"}
# SKU changes are sent grouped (one alert per product and kind) in this order, so the
# per-check limit never holds back a restock for the sake of a price change.
SKU_ALERT_ORDER = ("new_variant", "restock", "cart_hold", "low_stock", "price", "sold_out")

_BUILD_ID_RE = re.compile(rb'"buildId"\s*:\s*"([^"]+)"')
_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,4})?$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][\w-]*(?:/[A-Za-z0-9][\w-]*)*$")
# "Men's", "Unisex", dashes and spaces left at the end of a shared title prefix.
_SIZE_TAIL = re.compile(r"[\s\-–:]*((men|women)['’]?s|unisex|youth|kids?)?[\s\-–:]*$", re.I)
_UPPER_WORDS = {"gta", "rdr", "rdr2", "ii", "iii", "iv", "v", "vi", "ps4", "ps5", "xbx"}


class _RequestFailed(Exception):
    """A request still failed after its retries (network error, server error, bad data)."""


@register
class RockstarMonitor(BaseMonitor):
    type_id = "rockstar"
    name = "Rockstar Store"
    description = "New merch, restocks and low stock on the Rockstar Games Store"
    color = "#FCAF17"
    icon = "star"
    order = 20
    default_delay_ms = 60_000
    min_delay_ms = 10_000
    supports_proxies = True
    fields = [
        Field("keywords", "Keywords", kind="keywords", placeholder="hoodie, -kids, gta vi|vice",
              help="Leave empty to watch everything. Separate terms with commas: +word (or just word) must "
                   "appear, -word must not, a|b means either, a+b means both. Matches product and "
                   "size/edition names."),
        Field("alert_new", "New products", kind="toggle", default=True),
        Field("alert_variant", "New variants", kind="toggle", default=True,
              help="A new size, platform or edition of a product that was already in the store."),
        Field("alert_new_page", "New product pages in the sitemap", kind="toggle", default=True,
              help="A product page went up before its product data did, often a sign a drop is coming."),
        Field("alert_restock", "Restocks", kind="toggle", default=True),
        Field("alert_low_stock", "Low stock", kind="toggle", default=True,
              help="Sent once when stock drops to the threshold or below. It is sent again only after "
                   "stock recovers well above the threshold or the item sells out and restocks."),
        Field("alert_price", "Price changes", kind="toggle", default=True,
              help="One alert per product, for sizes you can buy. A store-wide sale comes as a single message."),
        Field("alert_soldout", "Sold out", kind="toggle", default=False),
        Field("low_stock_threshold", "Low stock at", kind="number", default=10, min=1, max=1000,
              help="Items with this many left or fewer count as low stock."),
        Field("include_digital", "Include games and digital items", kind="toggle", default=False,
              help="Also alert on digital and game SKUs, and check game pages as well as merch pages."),
        Field("locale", "Store language", default="en", placeholder="en", advanced=True,
              help="Language code used in the store's links, e.g. en, de, fr, ja or pt-BR. "
                   "Prices and stock come from the US store whichever you pick."),
        Field("collections", "Collections", kind="textarea", default="\n".join(DEFAULT_COLLECTIONS),
              advanced=True,
              help="Collection pages loaded on every check, one per line: the part of the link after "
                   "store.rockstargames.com/. Each one is a request per check."),
        Field("sitemap_interval_s", "Check the sitemap every (seconds)", kind="number", default=600, min=60,
              advanced=True,
              help="The sitemap lists every product page and is how brand-new pages are found."),
        Field("pdp_per_check", "Extra product pages per check", kind="number", default=3, min=0, max=50,
              advanced=True,
              help="Products that no collection shows are checked a few at a time, in rotation. "
                   "0 only watches the collections."),
        Field("request_gap_s", "Pause between requests (seconds)", kind="number", default=1.5, min=0, max=30,
              advanced=True, help="A short pause between requests makes rate limits less likely."),
        Field("baseline_full", "Load every product page on the first check", kind="toggle", default=False,
              advanced=True,
              help="Records the whole store straight away (about 200 requests, a few minutes). "
                   "When off, those pages are learned in rotation, silently."),
    ]

    # Not a form field: tests point this at a local fake store.
    base_url: ClassVar[str] = BASE_URL
    # Waits before the 2nd and 3rd try of a request that hit a network or server error.
    retry_backoff_s: ClassVar[tuple[float, ...]] = (3.0, 6.0)

    # --- class-level hooks -----------------------------------------------------------
    @classmethod
    def validate(cls, config: dict) -> dict:
        out = super().validate(config)
        out["locale"] = clean_locale(out["locale"])
        out["collections"] = "\n".join(parse_collections(out["collections"]))
        for key in ("low_stock_threshold", "sitemap_interval_s", "pdp_per_check"):
            out[key] = int(out[key])
        out["request_gap_s"] = float(out["request_gap_s"])
        return out

    @classmethod
    def target_label(cls, config: dict) -> str:
        host = urlsplit(BASE_URL).netloc
        locale = str(config.get("locale") or "en")
        return host if locale.lower() == "en" else f"{host} · {locale}"

    # --- running ---------------------------------------------------------------------
    def __init__(self, ctx: MonitorContext):
        super().__init__(ctx)
        # Fall back to field defaults so tasks saved by older versions keep working.
        self.opts = {f.key: self.config.get(f.key, f.default) for f in self.fields}
        self.base = self.base_url.rstrip("/")
        self.host = urlsplit(self.base).netloc.lower()
        self.locale = clean_locale(self.opts["locale"])
        self.collections = parse_collections(self.opts["collections"])
        self.threshold = int(self.opts["low_stock_threshold"])
        # Low stock re-arms only once stock is comfortably back above the threshold,
        # so a count bouncing 10 -> 11 -> 10 does not ping every time.
        self.rearm_above = max(2 * self.threshold, self.threshold + 10)
        self.include_digital = bool(self.opts["include_digital"])
        self.keywords = KeywordFilter.parse(self.opts["keywords"])
        # ``last_in``: skuId -> when a size was last seen in stock before it went out (ms).
        # ``cart_holds``: skuId -> last flip of a size whose cart-hold alert was sent; more
        # wait until CART_HOLD_QUIET_MS have passed since. Both are pruned as they expire.
        for key, empty in (("skus", {}), ("items", {}), ("sitemap", []), ("fresh_paths", []),
                           ("new_pages", []), ("low_alerted", {}), ("last_in", {}), ("cart_holds", {})):
            self.state.setdefault(key, empty)
        self._last_request = 0.0
        self._gone: dict[str, str] = {}      # page path -> buildId it was a 404 under
        self._gone_warned: set[str] = set()  # collections already reported as missing
        # Reset at the start of every check:
        self._new_items: set[str] = set()    # products first seen this check (no "new variant" for them)
        self._build_id_checked = False       # homepage already re-read this check
        self._changed = False
        self._sent = 0
        self._suppressed = 0
        # SKU changes found this check, sent together at its end: (item id, kind) ->
        # {"name": product name, "events": [(snapshot, detail line)]}
        self._pending: dict[tuple[str, str], dict] = {}
        # Watched SKUs seen this check: skuId -> {"start": snapshot before the check,
        # "in"/"out": some page showed it buyable / not, "product": name}. Restocks and
        # sell-outs are decided from these once every page is in.
        self._seen: dict[str, dict] = {}

    @property
    def baseline(self) -> bool:
        """True until the first full check has recorded the store (no alerts until then)."""
        return not self.state.get("baseline_done")

    def check(self) -> None:
        self._new_items = set()
        self._build_id_checked = False
        self._changed = False
        self._sent = self._suppressed = 0
        self._pending = {}
        self._seen = {}
        try:
            self._check()
        finally:
            # Also when the check failed half-way: what it found is already saved as seen.
            self._settle_stock()
            self._flush_pending()
            if self._suppressed:
                self.log(f"{self._suppressed} more changes were found in this check but not sent, to avoid "
                         f"flooding your channel (limit {MAX_ALERTS_PER_CHECK} per check)", "warning")
            if self._changed:
                self.ctx.save_state()

    def _check(self) -> None:
        baseline = self.baseline
        if baseline:
            self.ctx.set_status("First check: recording the store without alerting…")
        if self._sitemap_due():
            self._poll_sitemap()
        skip = self._poll_collections()
        skip |= self._poll_new_pages(skip)
        self._poll_rotation(skip, load_all=baseline and bool(self.opts["baseline_full"]))
        if baseline:
            tries = int(self.state.get("baseline_tries") or 0) + 1
            self.state["baseline_tries"] = tries
            self._changed = True
            if self.state["sitemap"] or tries >= BASELINE_SITEMAP_TRIES:
                self._finish_baseline()
            else:
                # Without the sitemap, products a failed collection shows next time would look new.
                self.log("The sitemap didn't load, so alerts stay off until it does (or for at most "
                         f"{BASELINE_SITEMAP_TRIES - tries} more checks): old products could otherwise look new",
                         "warning")
        self._show_status()

    # --- sitemap ---------------------------------------------------------------------
    def _sitemap_due(self) -> bool:
        if not self.state["sitemap"]:
            return True  # never loaded yet: try again on every check
        last = int(self.state.get("last_sitemap_ms") or 0)
        return now_ms() - last >= int(self.opts["sitemap_interval_s"]) * 1000

    def _poll_sitemap(self) -> None:
        self.state["last_sitemap_ms"] = now_ms()
        self._changed = True
        try:
            resp = self._get(f"{self.base}/sitemap.xml")
        except _RequestFailed as exc:
            self.log(f"Couldn't load the sitemap: {exc}. Trying again later.", "warning")
            return
        if resp.status != 200:
            self.log(f"Couldn't load the sitemap (HTTP {resp.status}). Trying again later.", "warning")
            return
        paths = parse_sitemap(resp.text, self.host)
        if not paths:
            self.log("The sitemap listed no product pages, keeping the previous list", "warning")
            return
        known = set(self.state["sitemap"])
        added = [p for p in paths if p not in known]
        self.state["sitemap"] = paths
        if not known or self.baseline:
            return  # first look at the sitemap: everything in it is "already there"
        # A product is "genuinely new" if its page appeared after the baseline (or is not
        # in the sitemap at all). Pages that left the sitemap no longer need remembering.
        listed = set(paths)
        fresh = [p for p in self.state["fresh_paths"] if p in listed]
        fresh += [p for p in added if p not in fresh]
        self.state["fresh_paths"] = fresh
        pending = self.state["new_pages"]
        pending.extend(p for p in added if p not in pending)
        if added:
            self.log(f"{_plural(len(added), 'new product page')} in the sitemap")

    # --- collections and product pages -----------------------------------------------
    def _poll_collections(self) -> set[str]:
        """Load every collection. Returns the product page paths they showed."""
        covered: set[str] = set()
        problems: list[str] = []
        for slug in self.collections:
            try:
                props = self._page_props(slug)
            except _RequestFailed as exc:
                problems.append(f"{slug}: {exc}")
                self.log(f"Couldn't load the “{slug}” collection: {exc}. Skipping it this check.", "warning")
                continue
            if props is None:
                problems.append(f"{slug}: not found")
                if slug not in self._gone_warned:
                    self._gone_warned.add(slug)
                    self.log(f"The “{slug}” collection wasn't found on the store (removed or renamed?). "
                             "It is skipped until it comes back.", "warning")
                continue
            self._gone_warned.discard(slug)
            items = self.state["items"]
            covered.update(items[i]["path"] for i in self._ingest(props) if items[i].get("path"))
        if problems and len(problems) == len(self.collections):
            raise MonitorError(f"Couldn't load any collection ({'; '.join(problems[:3])}). If this keeps "
                               "happening, check the collection names and store language in the task "
                               "settings, or try proxies.")
        return covered

    def _poll_new_pages(self, covered: set[str]) -> set[str]:
        """Load product pages that just appeared in the sitemap. A page with no product
        data yet is announced on its own. Returns the pages loaded. Pages beyond the
        per-check limit stay pending for the next check, so they aren't announced as
        having no data before they were ever loaded."""
        pending: list[str] = self.state["new_pages"]
        loaded: set[str] = set()
        index = 0
        while index < len(pending):
            path = pending[index]
            found: list[str] = []
            if path not in covered:
                if len(loaded) >= NEW_PAGES_FETCHED_PER_CHECK:
                    index += 1  # not loaded this check: keep it for the next one
                    continue
                found = self._poll_product(path)
                loaded.add(path)
            if not found and not any(item.get("path") == path for item in self.state["items"].values()):
                self._announce_new_page(path)
            pending.pop(index)  # only once handled, so a check cut short retries it
            self._changed = True
        return loaded

    def _poll_rotation(self, skip: set[str], *, load_all: bool) -> None:
        """Visit a few sitemap product pages that no collection shows, round-robin."""
        pages = [p for p in self.state["sitemap"] if p not in skip and self._in_rotation(p)]
        if not pages:
            return
        if load_all:
            self.log(f"Loading all {len(pages)} product pages for the first check, this takes a few minutes")
            picked = pages
        else:
            count = min(int(self.opts["pdp_per_check"]), len(pages))
            if count <= 0:
                return
            start = int(self.state.get("rr") or 0) % len(pages)
            picked = [pages[(start + i) % len(pages)] for i in range(count)]
            self.state["rr"] = (start + count) % len(pages)
            self._changed = True
        for path in picked:
            self._poll_product(path)

    def _in_rotation(self, path: str) -> bool:
        return path.startswith("merchandise/") or (self.include_digital and path.startswith("game/"))

    def _poll_product(self, path: str) -> list[str]:
        """Load one product page. Returns the item ids found on it."""
        try:
            props = self._page_props(path)
        except _RequestFailed as exc:
            self.log(f"Couldn't load the product page /{path}: {exc}", "warning")
            return []
        return [] if props is None else self._ingest(props, page_path=path)

    # --- HTTP ------------------------------------------------------------------------
    def _page_props(self, path: str) -> dict | None:
        """``pageProps`` of a store page via the Next.js data URL, or None if the page is gone."""
        if not self.state.get("build_id"):
            self._refresh_build_id()
        while True:
            build_id = self.state["build_id"]
            resp = self._get(f"{self.base}/_next/data/{build_id}/{self.locale}/{path}.json", headers=DATA_HEADERS)
            if resp.status != 404:
                break
            # A 404 means the site was redeployed (new buildId) or the page is gone.
            # The homepage is big, so it is re-read at most once per check.
            if self._build_id_checked or self._gone.get(path) == build_id:
                self._gone[path] = build_id
                return None
            self._refresh_build_id()
            if self.state["build_id"] == build_id:
                self._gone[path] = build_id
                return None
        if resp.status != 200:
            raise _RequestFailed(f"HTTP {resp.status}")
        self._gone.pop(path, None)
        try:
            data = resp.json()
        except ValueError:
            raise _RequestFailed("the store sent a web page instead of product data (a bot check?)") from None
        props = data.get("pageProps") if isinstance(data, dict) else None
        if not isinstance(props, dict):
            raise _RequestFailed("the store's page data had an unexpected format")
        return props

    def _refresh_build_id(self) -> None:
        """Read the site's current Next.js buildId from the homepage."""
        self._build_id_checked = True
        try:
            resp = self._get(f"{self.base}/")
        except _RequestFailed as exc:
            raise MonitorError(f"Couldn't load the store's homepage to find its current site version: {exc}") \
                from None
        match = _BUILD_ID_RE.search(resp.content) if resp.status == 200 else None
        if not match:
            raise MonitorError(f"Couldn't find the store's site version on its homepage (HTTP {resp.status}). "
                               "The site may have changed or shown a bot check; proxies or a longer delay "
                               "can help.")
        new = match.group(1).decode("ascii", "replace")
        old = self.state.get("build_id")
        if new != old:
            self.state["build_id"] = new
            self._changed = True
            self.log(f"The store was updated (site version {old} → {new})" if old else f"Store site version: {new}")

    def _get(self, url: str, headers: dict | None = None) -> Response:
        """GET with the pause between requests, and up to two retries on network or
        server errors. 429/430 go straight to the engine, which backs off or rotates proxy."""
        attempts = 1 + len(self.retry_backoff_s)
        problem = ""
        for attempt in range(attempts):
            if attempt:
                self.ctx.sleep(self.retry_backoff_s[attempt - 1])
            self._pace()
            try:
                resp = self.http.get(url, headers=headers)
            except NetworkError as exc:
                problem = str(exc)
                continue
            if resp.status in (429, 430):
                resp.raise_for_status()
            if resp.status >= 500:
                problem = f"HTTP {resp.status}"
                continue
            return resp
        raise _RequestFailed(f"{problem} (tried {attempts} times)")

    def _pace(self) -> None:
        wait = self._last_request + float(self.opts["request_gap_s"]) - time.monotonic()
        self.ctx.sleep(max(0.0, wait))  # also notices a stop request
        self._last_request = time.monotonic()

    # --- comparing -------------------------------------------------------------------
    def _ingest(self, props: dict, page_path: str | None = None) -> list[str]:
        """Record every product on one page and alert on what changed. Returns the item ids found."""
        skus = props.get("skus")
        if not isinstance(skus, dict):
            return []
        paths = slug_map(props)
        page_title = None
        if page_path:  # a product page: every item on it lives at this URL
            for item_id in skus:
                paths.setdefault(item_id, page_path)
            if len(skus) == 1:
                page_title = _page_item_title(props)
        items = self.state["items"]
        found = []
        for item_id, raw_skus in skus.items():
            raw_skus = [s for s in raw_skus if isinstance(s, dict)] if isinstance(raw_skus, list) else []
            if not raw_skus:
                continue
            found.append(item_id)
            snaps = [sku_snapshot(s) for s in raw_skus]
            for snap in snaps:
                snap["item"] = item_id  # the dict key is what ``items`` is keyed by
            item = items.get(item_id)
            is_new = item is None
            if item is None:
                item = items[item_id] = {"path": paths.get(item_id), "first_seen": now_ms()}
                self._new_items.add(item_id)
                self._changed = True
            elif paths.get(item_id) and not item.get("path"):
                item["path"] = paths[item_id]  # repairs products first seen without a link
                self._changed = True
            if page_title and item.get("name") != page_title:
                item["name"] = page_title
                self._changed = True
            name = item.get("name") or product_name([s["title"] for s in snaps])
            if is_new and not self.baseline and self._is_genuinely_new(item["path"]):
                self._announce_product(item_id, snaps, name)
            for raw, snap in zip(raw_skus, snaps):
                self._diff_sku(str(raw.get("skuId") or ""), snap, name)
        return found

    def _is_genuinely_new(self, path: str | None) -> bool:
        """Old product pages simply not visited yet are recorded silently: a product is new
        only if its page appeared in the sitemap after the baseline, is not in the sitemap
        at all (New Arrivals often shows it first), or has no known page."""
        return path is None or path in self.state["fresh_paths"] or path not in self.state["sitemap"]

    def _diff_sku(self, sku_id: str, new: dict, product: str) -> None:
        if not sku_id:
            return
        known = self.state["skus"]
        old = known.get(sku_id)
        watched = (not self.baseline and (new["physical"] or self.include_digital)
                   and self.keywords.matches(product, new["title"]))
        if watched and old is not None:
            seen = self._seen.setdefault(sku_id, {"start": old, "in": False, "out": False})
            seen["product"] = product
            if available(new):
                seen["in"] = True
            else:
                seen["out"] = True
                if seen["in"]:
                    # An earlier page of this check showed it buyable: the store's pages
                    # disagree for a moment (a unit going in or out of a cart). The buyable
                    # reading stands until the next check, so an alert's sizes and its
                    # "in stock" count tell the same story.
                    return
        if old != new:
            known[sku_id] = new
            self._changed = True
        if not watched:
            return
        money = _money(new["cur"], new["price"])
        if old is None:
            if new["item"] not in self._new_items:  # a whole new product was announced instead
                self._queue("new_variant", new, f"{money} - {stock_label(new, self.threshold)}", product)
            return
        # Restocks and sell-outs are decided in _settle_stock, once every page is in.
        was, is_now = available(old), available(new)
        self._track_low_stock(sku_id, old, new, was and is_now, product)
        old_price, new_price = _num(old.get("price")), _num(new["price"])
        # A size that can't be bought before or after the change is no news.
        if old_price is not None and new_price and abs(new_price - old_price) >= 0.005 and (was or is_now):
            line = f"{new['cur']} {_amount(old_price)} -> {_amount(new_price)}"
            orig = _num(new["orig"])
            if orig is not None and abs(orig - new_price) >= 0.005:
                line += f" (orig {_amount(orig)})"
            self._queue("price", new, line, product)

    def _track_low_stock(self, sku_id: str, old: dict, new: dict, still_available: bool, product: str) -> None:
        """Low stock fires once per dip below the threshold, then waits until stock is
        back above ``rearm_above`` (or the item sold out) before it can fire again.
        Stock going up is logged, so a count bouncing around is easy to explain."""
        alerted: dict = self.state["low_alerted"]
        stock, old_stock = _count(new), _count(old)
        if sku_id in alerted and (not available(new) or (stock or 0) > self.rearm_above):
            del alerted[sku_id]
            self._changed = True
        if not (still_available and new["physical"]) or stock is None or old_stock is None:
            return
        if stock > old_stock:
            self.log(f"Stock went up for {new['title']}: {stock_label(old, self.threshold)} → "
                     f"{stock_label(new, self.threshold)}")
        if 0 < stock <= self.threshold < old_stock and sku_id not in alerted:
            alerted[sku_id] = stock
            self._changed = True
            self._queue("low_stock", new,
                        f"{stock_label(new, self.threshold)}, was: {stock_label(old, self.threshold)}", product)

    def _settle_stock(self) -> None:
        """Restocks and sell-outs of this check, once every page is in. A size back with a
        unit or two that was in stock lately, or that the pages disagreed about, is a cart
        hold: one alert, then quiet until the size stops flipping for CART_HOLD_QUIET_MS.
        Sell-outs while that mute runs are kept quiet as well."""
        seen_now, self._seen = self._seen, {}
        now = now_ms()
        last_in: dict = self.state["last_in"]
        holds: dict = self.state["cart_holds"]
        for sku_id, seen in seen_now.items():
            new = self.state["skus"].get(sku_id)
            if new is None:
                continue
            old, product = seen["start"], seen["product"]
            was, is_now = available(old), available(new)
            disagreed = seen["in"] and seen["out"]
            if was == is_now and not disagreed:
                continue
            self._changed = True
            muted = sku_id in holds and now - holds[sku_id] < CART_HOLD_QUIET_MS
            if is_now and not was:
                money = _money(new["cur"], new["price"])
                stock = _count(new)
                recent = sku_id in last_in and now - last_in[sku_id] <= CART_HOLD_RECENT_MS
                if stock is not None and 0 < stock <= CART_HOLD_MAX_UNITS and (recent or disagreed):
                    holds[sku_id] = now
                    if muted:
                        self.log(f"{new['title']} is back with {int(stock)} again, most likely another cart "
                                 "hold: not sent")
                    else:
                        self._queue("cart_hold", new, f"{money} - {int(stock)} in stock (cart hold), "
                                                      f"was: {self._status(old)}", product)
                else:
                    holds.pop(sku_id, None)  # a real restock ends the mute
                    self._queue("restock", new, f"{money} - {stock_label(new, self.threshold)}, "
                                                f"was: {self._status(old)}", product)
                continue
            last_in[sku_id] = now  # it was in stock this check or just before it
            if muted:
                holds[sku_id] = now  # every flip restarts the quiet hour
            if was and not is_now and not muted:
                self._queue("sold_out", new, self._status(new), product)
        for table, keep_ms in ((last_in, CART_HOLD_RECENT_MS), (holds, CART_HOLD_QUIET_MS)):
            for sku_id in [s for s, ts in table.items() if now - ts >= keep_ms]:
                del table[sku_id]
                self._changed = True

    def _status(self, snap: dict) -> str:
        """Stock label that does not call a hidden or unbuyable item "in stock"."""
        label = stock_label(snap, self.threshold)
        if not available(snap) and label != "out of stock":
            return "not available"
        return label

    def _finish_baseline(self) -> None:
        self.state["baseline_done"] = True
        self.state.pop("baseline_tries", None)
        self._changed = True
        skus = self.state["skus"].values()
        in_stock = sum(1 for s in skus if s.get("physical") and available(s))
        self.log(f"Baseline: {len(self.state['items'])} products, {len(skus)} SKUs, {in_stock} physical in stock "
                 "· alerts are on from the next check")

    def _show_status(self) -> None:
        products: dict[str, bool] = {}   # item id -> any SKU in stock
        for snap in self.state["skus"].values():
            if snap.get("physical") or self.include_digital:
                item = str(snap.get("item"))
                products[item] = products.get(item, False) or available(snap)
        in_stock = sum(products.values())
        self.ctx.set_status(f"Watching {_plural(len(products), 'product')} · {in_stock:,} in stock")

    # --- alerts ----------------------------------------------------------------------
    def _product_url(self, item_id: str) -> str:
        path = (self.state["items"].get(item_id) or {}).get("path")
        return f"{self.base}/{path}" if path else f"{self.base}/"  # homepage only as a last resort

    def _announce_product(self, item_id: str, snaps: list[dict], name: str) -> None:
        if not self.include_digital:
            snaps = [s for s in snaps if s["physical"]]
        if not snaps or not self.keywords.matches(name, *(s["title"] for s in snaps)):
            return
        lines = [f"{s['title']}: {_money(s['cur'], s['price'])} - {stock_label(s, self.threshold)}" for s in snaps]
        alert = Alert(kind="new", title=name, url=self._product_url(item_id), image=_image_url(snaps[0]["img"]),
                      price=_price_range(snaps), description="\n".join(lines), key=f"{item_id}:new")
        alert.add_field("Stock", f"{sum(1 for s in snaps if available(s))}/{len(snaps)} in stock")
        alert.add_field("Sizes", ", ".join(str(s["size"]).upper() for s in snaps if s["size"]))
        alert.add_field("Platform", ", ".join(dict.fromkeys(p for p in map(_platform, snaps) if p)))
        self._send("new", alert)

    def _announce_new_page(self, path: str) -> None:
        title = title_from_path(path)
        if not self.keywords.matches(title, path):
            return
        alert = Alert(kind="new", title=title, url=f"{self.base}/{path}",
                      description="New product page in the sitemap — no product data yet", key=f"{path}:new")
        alert.add_field("Page", f"/{path}")
        self._send("new_page", alert)

    def _queue(self, kind: str, snap: dict, detail: str, product: str) -> None:
        """Note one SKU's change. They are sent at the end of the check, one alert per
        product and kind, so a jersey restocked in six sizes is one message, not six."""
        if self.opts[EVENT_TOGGLES[kind]]:
            group = self._pending.setdefault((str(snap["item"]), kind), {"name": product, "events": []})
            group["events"].append((snap, detail))

    def _flush_pending(self) -> None:
        pending, self._pending = self._pending, {}
        for kind in SKU_ALERT_ORDER:
            groups = [(item_id, group) for (item_id, k), group in pending.items() if k == kind]
            if kind == "price" and len(groups) > PRICE_SUMMARY_AFTER:
                self._send("price", self._price_summary(groups))  # a sale: one message, not one per product
                continue
            for item_id, group in groups:
                self._send(kind, self._product_alert(item_id, kind, group))

    def _item_name(self, item_id: str, group: dict) -> str:
        return (self.state["items"].get(item_id) or {}).get("name") or group["name"]

    def _product_alert(self, item_id: str, kind: str, group: dict) -> Alert:
        name = self._item_name(item_id, group)
        snaps = [snap for snap, _ in group["events"]]
        lines = []
        for snap, detail in group["events"]:
            label = str(snap["size"]).upper() if snap["size"] else snap["title"]
            lines.append(detail if label in ("", name) else f"{label}: {detail}")
        alert = Alert(kind=kind, title=name, url=self._product_url(item_id), price=_price_range(snaps),
                      description="\n".join(_cap_lines(lines)), key=f"{item_id}:{kind}")
        if kind in SKU_IMAGE_KINDS:
            alert.image = _image_url(snaps[0]["img"])
        alert.add_field("Stock", self._item_stock(item_id))
        alert.add_field("Platform", ", ".join(dict.fromkeys(p for p in map(_platform, snaps) if p)))
        if kind == "cart_hold":
            alert.add_field("Note", CART_HOLD_NOTE, inline=False)
        return alert

    def _price_summary(self, groups: list[tuple[str, dict]]) -> Alert:
        lines = [f"[{self._item_name(item_id, group)}]({self._product_url(item_id)}): {group['events'][0][1]}"
                 for item_id, group in groups[:SUMMARY_LISTED]]
        if len(groups) > SUMMARY_LISTED:
            lines.append(f"… +{len(groups) - SUMMARY_LISTED} more")
        return Alert(kind="price", title=f"Price changes on {len(groups)} products", url=f"{self.base}/",
                     description="\n".join(lines), key="price-summary")

    def _item_stock(self, item_id: str) -> str:
        """``3/6 in stock``: how many of a product's sizes or editions can be bought."""
        snaps = [s for s in self.state["skus"].values()
                 if s.get("item") == item_id and (s.get("physical") or self.include_digital)]
        return f"{sum(1 for s in snaps if available(s))}/{len(snaps)} in stock" if snaps else ""

    def _send(self, event: str, alert: Alert) -> None:
        if not self.opts[EVENT_TOGGLES[event]]:
            return
        if self._sent >= MAX_ALERTS_PER_CHECK:
            self._suppressed += 1
            return
        self._sent += 1
        alert.store = alert.store or self.name
        self.alert(alert)


# --- store data helpers (pure functions, unit-tested) ------------------------------
def slug_map(props: dict) -> dict[str, str]:
    """itemId -> product page path (``merchandise/<slug>`` or ``game/<slug>``), found by
    walking the Contentful page tree in ``pageProps.page``."""
    out: dict[str, str] = {}
    page = props.get("page")

    # Pass 1: a product card ({__typename, slug, item: {sys: {id}}}) links its main item.
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            prefix = PRODUCT_PAGE_TYPES.get(str(node.get("__typename") or ""))
            item_id = _sys_id(node.get("item"))
            slug = node.get("slug")
            if prefix and item_id and isinstance(slug, str) and slug and item_id not in out:
                out[item_id] = f"{prefix}/{slug}"
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    # Pass 2: items still unmapped belong to the nearest product page around them, e.g.
    # the GTA VI discs, which sit inside buy-gta-vi's editions rather than being its item.
    wanted = {str(k) for k in (props.get("skus") or {})} - set(out)

    def walk_nested(node: Any, owner: str | None) -> None:
        if not wanted:
            return
        if isinstance(node, dict):
            prefix = PRODUCT_PAGE_TYPES.get(str(node.get("__typename") or ""))
            slug = node.get("slug")
            if prefix and isinstance(slug, str) and slug:
                owner = f"{prefix}/{slug}"
            item_id = _sys_id(node)
            if owner and item_id in wanted:
                out[item_id] = owner
                wanted.discard(item_id)
            for value in node.values():
                walk_nested(value, owner)
        elif isinstance(node, list):
            for value in node:
                walk_nested(value, owner)

    walk(page)
    walk_nested(page, None)
    return out


def sku_snapshot(sku: dict) -> dict:
    """What is saved per SKU between checks."""
    attrs = sku.get("merchandiseAttributes")
    return {
        "item": sku.get("itemId"),
        "title": str(sku.get("itemTitle") or "").strip(),
        "size": attrs.get("size") if isinstance(attrs, dict) else None,
        "physical": bool(sku.get("isPhysical")),
        "stock": sku.get("stockAvailable"),
        "purchasable": bool(sku.get("purchasable")),
        "visible": sku.get("visible") is not False,   # the site treats a missing flag as visible
        "state": sku.get("purchaseState"),
        "price": sku.get("salePrice"),
        "orig": sku.get("originalPrice"),
        "cur": sku.get("currency"),
        "drm": sku.get("drm"),
        "release": sku.get("releaseDate") or 0,
        "img": sku.get("boxArt"),
    }


def available(snap: dict) -> bool:
    """Can it be bought right now? Digital SKUs have no stock count and count as available."""
    if not (snap.get("visible", True) and snap.get("purchasable") and snap.get("state") in (None, 1)):
        return False
    if snap.get("physical"):
        return (_num(snap.get("stock")) or 0) > 0
    return True


def stock_label(snap: dict, threshold: int = 10) -> str:
    if not snap.get("physical"):
        return "digital"
    stock = _num(snap.get("stock"))
    if stock is None or stock <= 0:
        return "out of stock"
    if stock >= UNLIMITED:
        return "in stock"
    return f"{int(stock)} left" + (" (LOW)" if stock <= threshold else "")


def product_name(titles: list[str]) -> str:
    """Product name from its SKU titles: ``X Tee Men's-S``, ``X Tee Men's-M`` -> ``X Tee``.
    A single title is returned as-is."""
    titles = [t for t in titles if t]
    if not titles:
        return "Unnamed product"
    if len(titles) == 1:
        return titles[0]
    prefix = os.path.commonprefix(titles)
    # Don't keep half a word: "Hoodie - XL" and "Hoodie - XXL" share "Hoodie - X".
    if prefix[-1:].isalnum() and any(len(t) > len(prefix) and t[len(prefix)].isalnum() for t in titles):
        prefix = re.sub(r"\w+$", "", prefix)
    name = _SIZE_TAIL.sub("", prefix).strip()
    return name if len(name) >= 4 else titles[0]


def parse_sitemap(xml: str, host: str) -> list[str]:
    """Sorted product page paths (``merchandise/...``, ``game/...``) on ``host``.
    Translated copies (``de/merchandise/...``) are left out."""
    paths = set()
    for loc in _LOC_RE.findall(xml):
        parts = urlsplit(unescape(loc))
        if parts.netloc.lower() != host:
            continue
        path = parts.path.strip("/")
        if path.startswith(("merchandise/", "game/")):
            paths.add(path)
    return sorted(paths)


def parse_collections(text: str) -> list[str]:
    """Collection slugs from the form: one per line (commas work too). Full links and
    ``/de/new-arrivals`` style paths are reduced to the slug."""
    out: list[str] = []
    for raw in re.split(r"[\r\n,]+", str(text or "")):
        raw = raw.strip()
        if not raw:
            continue
        slug = urlsplit(raw).path if "://" in raw else raw
        slug = slug.split("?", 1)[0].split("#", 1)[0].strip("/")
        if slug.endswith(".json"):
            slug = slug[:-5]
        first, _, rest = slug.partition("/")
        if rest and first in KNOWN_LOCALES:
            slug = rest
        if not _SLUG_RE.match(slug):
            raise ValueError(f"“{raw}” isn't a collection name. Use the part of the link after "
                             "store.rockstargames.com/, e.g. new-arrivals")
        if slug not in out:
            out.append(slug)
    if not out:
        raise ValueError("Add at least one collection, e.g. new-arrivals")
    return out


def clean_locale(text: str) -> str:
    """``""`` -> ``en``, ``pt-br`` -> ``pt-BR``. Raises ValueError for anything that is not a language code."""
    locale = str(text or "").strip().strip("/") or "en"
    if not _LOCALE_RE.match(locale):
        raise ValueError(f"“{text}” isn't a store language code. Use one like en, de, fr, ja or pt-BR")
    return {known.lower(): known for known in KNOWN_LOCALES}.get(locale.lower(), locale)


def title_from_path(path: str) -> str:
    """``merchandise/buy-vice-beach-hoodie`` -> ``Vice Beach Hoodie``, ``game/buy-gta-vi`` -> ``GTA VI``."""
    slug = path.rstrip("/").rsplit("/", 1)[-1]
    if slug.startswith("buy-") and len(slug) > 4:
        slug = slug[4:]
    words = [w for w in re.split(r"[-_]+", slug) if w]
    return " ".join(w.upper() if w.lower() in _UPPER_WORDS else w.capitalize() for w in words) or path


def _page_item_title(props: dict) -> str | None:
    """A product page's own title (``page.item.title``). Game pages usually have none."""
    page = props.get("page")
    item = page.get("item") if isinstance(page, dict) else None
    title = item.get("title") if isinstance(item, dict) else None
    return title.strip() if isinstance(title, str) and title.strip() else None


def _sys_id(node: Any) -> str | None:
    sys = node.get("sys") if isinstance(node, dict) else None
    item_id = sys.get("id") if isinstance(sys, dict) else None
    return str(item_id) if item_id else None


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _count(snap: dict) -> float | None:
    """A physical SKU's stock as a number (UNLIMITED included), else None."""
    return _num(snap.get("stock")) if snap.get("physical") else None


def _amount(value: float) -> str:
    return f"{value:,.2f}"


def _money(currency: Any, value: Any) -> str:
    number = _num(value)
    amount = "?" if number is None else _amount(number)
    return f"{currency} {amount}" if currency else amount


def _price_range(snaps: list[dict]) -> str:
    prices = sorted({p for p in (_num(s["price"]) for s in snaps) if p})
    if not prices:
        return ""
    currency = snaps[0]["cur"]
    if len(prices) == 1:
        return _money(currency, prices[0])
    return f"{_money(currency, prices[0])} – {_amount(prices[-1])}"


def _platform(snap: dict) -> str:
    drm = str(snap.get("drm") or "").strip()
    return "" if drm.lower() in ("", "not applicable") else drm


def _image_url(img: Any) -> str:
    if not isinstance(img, str):
        return ""
    if img.startswith("//"):
        return f"https:{img}"
    return img if img.startswith(("http://", "https://")) else ""


def _cap_lines(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_SKU_LINES:
        return lines
    return lines[:MAX_SKU_LINES] + [f"… +{len(lines) - MAX_SKU_LINES} more"]


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"
