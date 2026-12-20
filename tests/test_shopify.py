"""Shopify monitor: URL handling, store name, paging, change detection and alert
format, all against a fake store on 127.0.0.1."""

from __future__ import annotations

import time

import pytest

from monitorapp.engine import Engine
from monitorapp.http import HAVE_CURL_CFFI, HttpError, RateLimited
from monitorapp.monitors import MonitorError, shopify
from monitorapp.monitors.shopify import FORGET_MISSING_AFTER_MS, ShopifyMonitor
from monitorapp.storage import Storage
from tests.fake_shopify import FakeShopify, make_product
from tests.helpers import make_ctx, serve


def start(base: str, state: dict | None = None, *, prefer: str = "urllib", **config):
    """Validate a config like the engine does and build a ready monitor."""
    cfg = ShopifyMonitor.validate({"url": base, "page_delay_ms": 0, **config})
    ctx, cap = make_ctx(cfg, state, prefer=prefer)
    monitor = ShopifyMonitor(ctx)
    monitor.setup()
    return monitor, cap


def field(alert, name: str) -> dict:
    return next(f for f in alert.fields if f["name"] == name)


def warning_logs(cap) -> list[str]:
    return [msg for level, msg in cap.logs if level == "warning"]


# --- config ------------------------------------------------------------------------------
@pytest.mark.parametrize("typed, expected", [
    ("kith.com", "https://kith.com"),
    ("  https://www.Soleplayatl.com/products.json?limit=1140  ", "https://www.soleplayatl.com"),
    ("x.com/collections/y", "https://x.com"),
    ("HTTP://Shop.Example.com:8080/a?b=c", "http://shop.example.com:8080"),
    ("https://kith.com:443/", "https://kith.com"),
    ("http://127.0.0.1:8765/products.json", "http://127.0.0.1:8765"),
])
def test_validate_normalises_any_store_link_to_its_origin(typed, expected):
    assert ShopifyMonitor.validate({"url": typed})["url"] == expected


@pytest.mark.parametrize("typed", ["not a url", "kith", "ftp://kith.com", "http://", "https://exa mple.com",
                                   "kith.com:99999"])
def test_validate_rejects_junk_with_a_clear_message(typed):
    with pytest.raises(ValueError) as err:
        ShopifyMonitor.validate({"url": typed})
    assert typed.strip() in str(err.value)


def test_validate_requires_a_store_url():
    with pytest.raises(ValueError, match="Store URL is required"):
        ShopifyMonitor.validate({"url": "  "})


@pytest.mark.parametrize("typed, expected", [
    ("", "/products.json"),
    ("/collections/new-arrivals/products.json", "/collections/new-arrivals/products.json"),
    ("collections/new", "/collections/new/products.json"),
    ("https://kith.com/collections/x/products.json?limit=1140&page=2", "/collections/x/products.json"),
])
def test_validate_cleans_up_the_feed_path(typed, expected):
    assert ShopifyMonitor.validate({"url": "kith.com", "endpoint": typed})["endpoint"] == expected


def test_validate_rejects_a_feed_that_is_not_products_json():
    with pytest.raises(ValueError, match="products.json"):
        ShopifyMonitor.validate({"url": "kith.com", "endpoint": "/meta.json"})


def test_defaults_metadata_and_task_label():
    cfg = ShopifyMonitor.validate({"url": "https://www.kith.com/collections/new"})
    assert cfg["alert_new"] and cfg["alert_variant"] and cfg["alert_restock"]
    assert not cfg["alert_price"] and not cfg["alert_soldout"] and not cfg["cache_buster"]
    assert cfg["new_only"] is False and cfg["first_page_only"] is False
    assert (cfg["max_alerts"], cfg["full_scan_every"], cfg["page_delay_ms"]) == (25, 1, 1000)
    assert ShopifyMonitor.target_label(cfg) == "kith.com"
    assert ShopifyMonitor.default_task_name(cfg) == "Shopify · kith.com"
    meta = ShopifyMonitor.meta()
    assert (meta["type"], meta["color"], meta["icon"], meta["order"]) == ("shopify", "#95BF47", "bag", 10)
    assert (meta["default_delay_ms"], meta["min_delay_ms"]) == (30_000, 1_000)
    url_field = meta["fields"][0]
    assert url_field["key"] == "url" and url_field["multi"] and url_field["required"]
    advanced = {f["key"] for f in meta["fields"] if f["advanced"]}
    assert advanced == {"endpoint", "ping", "atc_links", "max_alerts", "full_scan_every", "page_delay_ms",
                        "cache_buster"}
    # "New products only" greys out the options it makes moot; "First page only" keeps the
    # alert toggles but greys out the paging options, which only apply to full scans.
    disabled_by = {f["key"]: f["disabled_by"] for f in meta["fields"] if "disabled_by" in f}
    assert disabled_by == {
        "first_page_only": "new_only",
        "alert_variant": "new_only", "alert_restock": "new_only", "alert_price": "new_only",
        "alert_soldout": "new_only",
        "full_scan_every": ["new_only", "first_page_only"], "page_delay_ms": ["new_only", "first_page_only"],
    }
    keys = [f["key"] for f in meta["fields"]]
    assert keys.index("first_page_only") == keys.index("new_only") + 1  # the two modes sit together


# --- store name ----------------------------------------------------------------------------
def test_store_name_comes_from_meta_json_and_is_remembered():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        assert monitor.state["name"] == "Mock & Co"
        assert cap.status == "Watching 1 product on Mock & Co"
        # A restart with the saved state does not ask again.
        store.requests.clear()
        again, _ = start(base, monitor.state)
        again.check()
        assert not any(path.startswith("/meta.json") for path in store.requests)


def test_prices_are_shown_in_the_store_currency():
    store = FakeShopify([make_product(1)], currency="GBP")
    with serve(store.handle) as base:
        monitor, cap = start(base, alert_price=True)
        monitor.check()
        assert monitor.state["currency"] == "GBP"
        store.products.append(make_product(2, price="120"))
        store.product(1)["variants"][0]["price"] = "95.5"
        monitor.check()
    price, new = cap.alerts
    assert (price.kind, new.kind) == ("price", "new")
    assert new.price == "GBP 120.00"
    assert price.price == "GBP 95.50 – GBP 150.00"
    assert field(price, "Price Changes")["value"] == "8: ~~GBP 150.00~~ -> **GBP 95.50**"


def test_currency_is_looked_up_for_tasks_saved_with_only_a_name():
    store = FakeShopify([make_product(1)], currency="EUR")
    with serve(store.handle) as base:
        monitor, _ = start(base, {"name": "Saved Name"})
        monitor.check()
    assert monitor.state["currency"] == "EUR" and monitor.state["name"] == "Saved Name"


def test_store_name_falls_back_to_the_domain():
    store = FakeShopify([make_product(1)], name=None)
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        host = base.split("://")[1]
        assert "name" not in monitor.state
        assert cap.status == f"Watching 1 product on {host}"
        store.products.append(make_product(2))
        monitor.check()
        assert cap.alerts[0].store == host
        # Looked up once per run, not on every check.
        assert sum(path.startswith("/meta.json") for path in store.requests) == 1


# --- fetching ------------------------------------------------------------------------------
def test_pages_through_large_catalogues_and_seeds_silently():
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        assert monitor.http.backend == "urllib"
        monitor.check()
    assert [q["page"] for q in store.feed_requests()] == ["1", "2", "3"]
    assert all(q["limit"] == "250" and "_" not in q for q in store.feed_requests())
    assert len(monitor.state["products"]) == 600 and monitor.state["seeded"]
    assert cap.alerts == []
    assert ("info", "Seeded 600 products — watching for changes") in cap.logs
    assert cap.dirty > 0


def test_cache_buster_and_collection_feed():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, _ = start(base, cache_buster=True, endpoint="/collections/new/products.json")
        monitor.check()
    assert store.requests[-1].startswith("/collections/new/products.json?")
    assert store.feed_requests()[-1]["_"].isdigit()


def test_404_means_not_a_shopify_store():
    store = FakeShopify()
    store.mode = "404"
    with serve(store.handle) as base:
        monitor, _ = start(base)
        with pytest.raises(MonitorError, match="returned 404 — this isn't a Shopify store"):
            monitor.check()


@pytest.mark.parametrize("locked_mode", ["password", "password401"])
def test_a_store_on_its_password_page_is_waited_for_without_errors(locked_mode):
    store = FakeShopify([make_product(1, "Old Tee")])
    store.mode = locked_mode
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()   # no exception: the engine keeps its normal pace and shows no error
        monitor.check()
        assert cap.status == "Mock & Co: password page up · waiting for it to open"
        assert monitor.state["password_up"] and "seeded" not in monitor.state
        assert [m for _, m in cap.logs if "password page" in m] == [
            "Mock & Co is on its password page. You'll get an alert when it opens."]
        store.mode = "ok"
        monitor.check()
        monitor.check()
    [alert] = cap.alerts   # the store opening; without + keywords the products are recorded silently
    assert (alert.kind, alert.title, alert.url, alert.key) == (
        "available", "Mock & Co is open (password page removed)", base, "store-open")
    assert field(alert, "Products live")["value"] == "1"
    assert field(alert, "Newest")["value"] == f"[Old Tee]({base}/products/air-test-1)"
    assert alert.links == [{"label": "Store", "url": base}, {"label": "Cart", "url": f"{base}/cart"}]
    assert monitor.state["seeded"] and "password_up" not in monitor.state
    assert cap.status == "Watching 1 product on Mock & Co"


def test_a_401_that_is_not_a_password_page_is_still_an_error():
    store = FakeShopify([make_product(1)])
    store.shopify_headers = False
    store.fail_pages = {1: [401]}
    with serve(store.handle) as base:
        monitor, cap = start(base)
        with pytest.raises(HttpError, match="HTTP 401"):
            monitor.check()
        assert "password_up" not in monitor.state


def test_a_drop_behind_the_password_page_alerts_the_keyword_matches():
    store = FakeShopify([])
    store.mode = "password"
    with serve(store.handle) as base:
        monitor, cap = start(base, keywords="jordan", ping="<@&1>")
        monitor.check()
        store.products = [make_product(1, "Old Tee"), make_product(2, "Jordan 4 Retro"),
                          make_product(3, "Jordan 1 Low")]
        store.product(2)["published_at"] = "2026-12-10T10:00:00-05:00"
        store.product(3)["published_at"] = "2026-12-10T11:00:00-05:00"
        store.mode = "ok"
        monitor.check()
        monitor.check()
    assert [(a.kind, a.title) for a in cap.alerts] == [
        ("available", "Mock & Co is open (password page removed)"), ("new", "Jordan 4 Retro"),
        ("new", "Jordan 1 Low")]
    assert all(a.content == "<@&1>" for a in cap.alerts)
    opened = cap.alerts[0]
    assert field(opened, "Products live")["value"] == "3"
    assert field(opened, "Newest matching")["value"] == (
        f"[Jordan 1 Low]({base}/products/air-test-3)\n[Jordan 4 Retro]({base}/products/air-test-2)")
    assert len(monitor.state["products"]) == 3


def test_a_store_that_locks_and_reopens_alerts_the_opening_and_its_new_products():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.mode = "password"
        monitor.check()
        store.products.append(make_product(2, "Fresh Drop"))
        store.mode = "ok"
        monitor.check()
    assert [(a.kind, a.title) for a in cap.alerts] == [
        ("available", "Mock & Co is open (password page removed)"), ("new", "Fresh Drop")]


def test_a_locked_store_keeps_its_task_running_without_errors(tmp_path):
    store = FakeShopify([make_product(1)])
    store.mode = "password"
    with serve(store.handle) as base:
        eng = Engine(Storage(tmp_path / "data"))
        try:
            [task] = eng.create_tasks({"type": "shopify", "config": {"url": base, "page_delay_ms": 0},
                                       "delay_ms": 1000, "start": True})
            deadline = time.monotonic() + 10
            while not eng.get_task(task["id"])["checks"] and time.monotonic() < deadline:
                time.sleep(0.02)
            view = eng.get_task(task["id"])
        finally:
            eng.shutdown(timeout=2)
    assert view["checks"] >= 1 and view["errors"] == 0
    assert view["status"] == "running" and "password page up" in view["status_text"]


def test_first_scan_shows_progress_instead_of_connecting():
    # A big store's first scan takes minutes; the task row must show it is working.
    store = FakeShopify([make_product(i) for i in range(1, 601)])  # 3 pages
    with serve(store.handle) as base:
        monitor, cap = start(base)
        seen = []
        monitor.ctx._set_status = seen.append
        monitor.check()
        progress = [s for s in seen if s.startswith("First scan")]
        assert progress == ["First scan: reading Mock & Co's products · page 1",
                            "First scan: reading Mock & Co's products · page 2 · 250 so far",
                            "First scan: reading Mock & Co's products · page 3 · 500 so far"]
        assert seen[-1].startswith("Watching 600 products")
        seen.clear()
        monitor.check()  # later scans keep the normal status
        assert not any(s.startswith("First scan") for s in seen)


def test_parked_domain_is_reported_as_a_wrong_address():
    # A typo'd domain (e.g. afewstore.com for afew-store.com) is often parked: it answers
    # with an odd status and no Shopify headers.
    def parked(handler):
        handler.server_version = "Parking/1.0"  # the Server header parking services send
        return 441, {}, b""

    with serve(parked) as base:
        monitor, _ = start(base)
        with pytest.raises(MonitorError, match="answered HTTP 441 and looks like a parked domain.*Check the store address"):
            monitor.check()


def test_non_shopify_site_is_reported_as_a_wrong_address():
    store = FakeShopify([make_product(1)])
    store.shopify_headers = False
    store.mode = "html"
    with serve(store.handle) as base:
        monitor, _ = start(base)
        with pytest.raises(MonitorError, match="doesn't look like a Shopify store. Check the store address"):
            monitor.check()


def test_shopify_error_statuses_are_not_called_a_wrong_address():
    store = FakeShopify([make_product(i) for i in range(1, 4)])
    store.fail_pages[1] = [403]
    with serve(store.handle) as base:
        monitor, _ = start(base)
        with pytest.raises(HttpError) as info:
            monitor.check()
        assert info.value.status == 403 and "Check the store address" not in str(info.value)


def test_bot_wall_page_is_reported():
    store = FakeShopify([make_product(1)])
    store.mode = "html"
    with serve(store.handle) as base:
        monitor, _ = start(base)
        with pytest.raises(MonitorError, match="web page instead of product data"):
            monitor.check()


def test_429_raises_rate_limited_for_the_engine():
    store = FakeShopify([make_product(1)])
    store.mode = "429"
    with serve(store.handle) as base:
        monitor, _ = start(base)
        with pytest.raises(RateLimited) as err:
            monitor.check()
    assert err.value.status == 429 and err.value.retry_after == 7
    assert len(store.feed_requests()) == 1   # page 1 is left to the engine's back-off


@pytest.fixture
def quick_page_retries(monkeypatch):
    monkeypatch.setattr(shopify, "PAGE_RETRY_MIN_WAIT_S", 0.0)


def test_a_throttled_later_page_is_retried_in_place(quick_page_retries):
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    store.fail_pages[3] = [429, 503]
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
    assert [q["page"] for q in store.feed_requests()] == ["1", "2", "3", "3", "3"]
    assert monitor.state["seeded"] and len(monitor.state["products"]) == 600
    assert [m for _, m in cap.logs if m.startswith("Page 3 of Mock & Co: HTTP 429")]


def test_page_one_changes_are_still_reported_when_a_later_page_keeps_failing(quick_page_retries):
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.products.insert(0, make_product(9000, "Brand New Dunk"))
        store.fail_pages[3] = [429] * 3
        with pytest.raises(RateLimited):
            monitor.check()
        assert cap.kinds() == ["new"] and cap.alerts[0].title == "Brand New Dunk"
        assert not any("missing_since" in snap for snap in monitor.state["products"].values())
        monitor.check()   # the page loads again: nothing is alerted twice
    assert cap.kinds() == ["new"]


def test_the_first_scan_must_be_complete_before_anything_is_recorded(quick_page_retries):
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    store.fail_pages[2] = [404]
    with serve(store.handle) as base:
        monitor, _ = start(base)
        with pytest.raises(MonitorError, match="404"):
            monitor.check()
        store.fail_pages[2] = [500] * 3
        with pytest.raises(HttpError):
            monitor.check()
    assert "seeded" not in monitor.state and "products" not in monitor.state


# --- alerts --------------------------------------------------------------------------------
def test_new_product_alert_has_the_original_layout():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.products.append(make_product(2, "Dunk Low Panda", available=[True, False, True], price="110"))
        store.product(2)["variants"][2]["price"] = "1250.5"
        monitor.check()
    [alert] = cap.alerts
    assert (alert.kind, alert.title, alert.store) == ("new", "Dunk Low Panda", "Mock & Co")
    assert alert.url == f"{base}/products/air-test-2"
    assert alert.image == "https://cdn.example.com/2.jpg"
    assert alert.price == "$110.00 – $1,250.50"
    assert alert.key == "2:new"
    assert alert.content == ""
    assert [f["name"] for f in alert.fields] == ["Stock", "Brand", "Available", "SKU"]
    assert field(alert, "Stock") == {"name": "Stock", "value": "2/3 variants available", "inline": True}
    assert field(alert, "Brand")["value"] == "Nike"
    assert field(alert, "Available")["value"] == f"[8]({base}/cart/200:1)\n[10]({base}/cart/202:1)"
    assert field(alert, "Available")["inline"] is False
    assert field(alert, "SKU") == {"name": "SKU", "value": "SKU2", "inline": True}
    assert alert.links == [{"label": "Product", "url": alert.url}, {"label": "Cart", "url": f"{base}/cart"},
                           {"label": "Checkout", "url": f"{base}/checkout"}]


def test_new_product_all_sold_out_and_single_size():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.products.append(make_product(2, available=False))
        store.products.append(make_product(3, sizes=("Default Title",)))
        store.products[-1]["images"] = []
        store.products[-1]["variants"][0]["featured_image"] = {"src": "https://cdn.example.com/v.jpg"}
        monitor.check()
    sold_out, single = cap.alerts
    assert field(sold_out, "Sizes (all sold out)")["value"] == "8 ~~OOS~~\n9 ~~OOS~~\n10 ~~OOS~~"
    assert field(single, "Available")["value"] == f"[One Size]({base}/cart/300:1)"
    assert single.image == "https://cdn.example.com/v.jpg"
    assert single.price == "$150.00"


def test_new_variant_alert_lists_only_the_added_sizes():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.product(1)["variants"].append({"id": 199, "title": "11", "available": True, "price": "150.00"})
        monitor.check()
    [alert] = cap.alerts
    assert alert.kind == "new_variant" and alert.key == "1:new_variant"
    assert field(alert, "Added")["value"] == f"[11]({base}/cart/199:1)"
    assert field(alert, "Stock")["value"] == "4/4 variants available"


def test_restock_alert_lists_restocked_sizes_with_cart_links():
    store = FakeShopify([make_product(1, available=[False, False, True])])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.product(1)["variants"][0]["available"] = True
        monitor.check()
        assert cap.kinds() == ["restock"]
        assert field(cap.alerts[0], "Restocked")["value"] == f"[8]({base}/cart/100:1)"
        cap.clear()
        monitor.check()  # nothing changed since
    assert cap.alerts == []


def test_add_to_cart_links_can_be_turned_off():
    store = FakeShopify([make_product(1, available=False)])
    with serve(store.handle) as base:
        monitor, cap = start(base, atc_links=False)
        monitor.check()
        store.product(1)["variants"][1]["available"] = True
        monitor.check()
    assert field(cap.alerts[0], "Restocked")["value"] == "9"


def test_price_changes_are_compared_as_numbers_and_off_by_default():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        quiet, quiet_cap = start(base)
        loud, loud_cap = start(base, alert_price=True)
        quiet.check()
        loud.check()
        store.product(1)["variants"][0]["price"] = "150.0"   # same number, different text
        loud.check()
        assert loud_cap.alerts == []
        store.product(1)["variants"][0]["price"] = "120.00"
        quiet.check()
        loud.check()
    assert quiet_cap.alerts == []
    [alert] = loud_cap.alerts
    assert alert.kind == "price"
    assert field(alert, "Price Changes")["value"] == "8: ~~$150.00~~ -> **$120.00**"
    assert alert.price == "$120.00 – $150.00"


def test_sold_out_alert_when_the_last_size_sells_out():
    store = FakeShopify([make_product(1, available=[True, False, False])])
    with serve(store.handle) as base:
        quiet, quiet_cap = start(base)
        loud, loud_cap = start(base, alert_soldout=True)
        quiet.check()
        loud.check()
        store.product(1)["variants"][0]["available"] = False
        quiet.check()
        loud.check()
    assert quiet_cap.alerts == []
    [alert] = loud_cap.alerts
    assert alert.kind == "sold_out"
    assert [f["name"] for f in alert.fields] == ["Stock", "Brand", "SKU"]
    assert field(alert, "Stock")["value"] == "0/3 variants available"


def test_long_size_lists_are_capped_and_split_into_discord_sized_fields():
    sizes = [f"EU {40 + i / 2:g} / Very Long Colourway Name" for i in range(40)]
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        store.products.append(make_product(2, sizes=sizes))
        monitor.check()
    [alert] = cap.alerts
    lists = [f for f in alert.fields if f["name"] in ("Available", "​")]
    assert len(lists) > 1 and lists[0]["name"] == "Available"
    assert all(f["name"] == "​" for f in lists[1:])
    assert all(len(f["value"]) <= 1024 for f in lists)
    lines = "\n".join(f["value"] for f in lists).split("\n")
    assert len(lines) == 31 and lines[-1] == "… +10 more"


def test_keywords_filter_alerts_and_trigger_the_ping():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base, keywords="+dunk, -kids", ping="<@&123>")
        monitor.check()
        store.products += [make_product(2, "Dunk Low Panda"), make_product(3, "Dunk Low Kids"),
                           make_product(4, "Air Max 90"), make_product(5, "Low Top", tags=["dunk"])]
        monitor.check()
    assert [a.title for a in cap.alerts] == ["Dunk Low Panda", "Low Top"]
    assert all(a.content == "<@&123>" for a in cap.alerts)


def test_ping_needs_a_plus_keyword():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base, ping="@everyone")
        assert any("only sent for products matching a + keyword" in msg for msg in warning_logs(cap))
        monitor.check()
        store.products.append(make_product(2))
        monitor.check()
    assert cap.alerts[0].content == ""


# --- state safety --------------------------------------------------------------------------
def test_products_that_drop_out_and_return_are_not_new_again():
    store = FakeShopify([make_product(1), make_product(2, available=False)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        hidden = store.products.pop()
        monitor.check()
        assert "missing_since" in monitor.state["products"]["2"]
        assert cap.status == "Watching 1 product on Mock & Co"
        hidden["variants"][0]["available"] = True
        store.products.append(hidden)
        monitor.check()
    assert cap.kinds() == ["restock"]
    assert "missing_since" not in monitor.state["products"]["2"]


def test_products_missing_for_30_days_are_forgotten():
    store = FakeShopify([make_product(1), make_product(2)])
    with serve(store.handle) as base:
        monitor, _ = start(base)
        monitor.check()
        store.products.pop()
        monitor.check()
        monitor.state["products"]["2"]["missing_since"] -= FORGET_MISSING_AFTER_MS + 1
        monitor.check()
    assert list(monitor.state["products"]) == ["1"]


def test_an_empty_feed_does_not_wipe_the_saved_catalogue():
    store = FakeShopify([make_product(1), make_product(2)])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        saved = repr(monitor.state)
        store.products = []
        monitor.check()
        monitor.check()
        assert repr(monitor.state) == saved
        assert len([m for m in warning_logs(cap) if "returned 0 products but had 2" in m]) == 1
        store.products = [make_product(1), make_product(2)]
        monitor.check()
    assert cap.alerts == []


def test_a_store_with_no_products_yet_alerts_everything_that_appears():
    store = FakeShopify([])
    with serve(store.handle) as base:
        monitor, cap = start(base)
        monitor.check()
        assert monitor.state["seeded"] and monitor.state["products"] == {}
        assert any("anything that appears will be alerted" in msg for _, msg in cap.logs)
        store.products = [make_product(1), make_product(2)]
        monitor.check()
    assert cap.kinds() == ["new", "new"]


def test_quick_checks_load_page_one_between_full_scans():
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    store.product(599)["variants"][0]["available"] = False
    with serve(store.handle) as base:
        monitor, cap = start(base, full_scan_every=3)
        pages, kinds = [], []
        for _ in range(4):
            before = len(store.feed_requests())
            monitor.check()
            pages.append(len(store.feed_requests()) - before)
            kinds.append(cap.kinds())
            cap.clear()
            if len(pages) == 1:
                # A new product lands on page 1; a restock happens on page 3.
                store.products.insert(0, make_product(9000, "Fresh Drop"))
                store.product(599)["variants"][0]["available"] = True
    assert pages == [3, 1, 1, 3]
    # Quick checks catch page 1 straight away; the rest waits for the next full scan.
    assert kinds == [[], ["new"], [], ["restock"]]
    # Products off page 1 were not treated as missing during the quick checks.
    assert not any("missing_since" in snap for snap in monitor.state["products"].values())


# --- new products only ---------------------------------------------------------------------
def test_new_products_only_reads_page_one_every_time():
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    with serve(store.handle) as base:
        monitor, cap = start(base, new_only=True)
        monitor.check()
        assert len(store.feed_requests()) == 1
        assert len(monitor.state["products"]) == 250 and cap.alerts == []
        assert ("info", "Recorded the newest 250 products — watching for new ones") in cap.logs
        assert cap.status == "Watching Mock & Co for new products · newest 250 checked each time"
        store.products.insert(0, make_product(9000, "Fresh Drop"))
        monitor.check()
    assert len(store.feed_requests()) == 2
    assert [(a.kind, a.title) for a in cap.alerts] == [("new", "Fresh Drop")]
    # The product pushed off page 1 is remembered, not treated as missing.
    assert "250" in monitor.state["products"] and "missing_since" not in monitor.state["products"]["250"]


def test_new_products_only_sends_no_restock_size_price_or_sold_out_alerts():
    store = FakeShopify([make_product(1, available=False), make_product(2)])
    with serve(store.handle) as base:
        monitor, cap = start(base, new_only=True, alert_price=True, alert_soldout=True)
        monitor.check()
        store.product(1)["variants"][0]["available"] = True             # restock
        store.product(2)["variants"].append({"id": 299, "title": "11", "available": True, "price": "150.00"})
        for v in store.product(2)["variants"]:
            v["price"] = "99.00"                                       # price change
        monitor.check()
        for v in store.product(1)["variants"]:
            v["available"] = False                                     # sold out
        monitor.check()
    assert cap.alerts == []


def test_new_products_only_alerts_a_product_pushed_up_onto_page_one():
    # Removing a product on page 1 moves the first one from page 2 up: it shows as new.
    store = FakeShopify([make_product(i) for i in range(1, 300)])
    with serve(store.handle) as base:
        monitor, cap = start(base, new_only=True)
        monitor.check()
        del store.products[0]
        monitor.check()
    assert [a.title for a in cap.alerts] == ["Air Test 251"]


def test_new_products_only_still_honours_the_new_products_toggle_and_keywords():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base, new_only=True, keywords="+dunk")
        monitor.check()
        store.products[:0] = [make_product(2, "Dunk Low"), make_product(3, "Air Max")]
        monitor.check()
        assert [a.title for a in cap.alerts] == ["Dunk Low"]
        off, cap_off = start(base, new_only=True, alert_new=False)
        off.check()
        store.products.insert(0, make_product(4))
        off.check()
    assert cap_off.alerts == []


def test_new_products_only_forgets_products_off_page_one_after_30_days():
    store = FakeShopify([make_product(i) for i in range(1, 252)])
    with serve(store.handle) as base:
        monitor, _ = start(base, new_only=True)
        monitor.check()
        store.products.insert(0, make_product(9000))
        monitor.check()
        assert "250" in monitor.state["products"]  # slid to page 2, still remembered
        monitor.state["products"]["250"]["last_seen_ms"] -= FORGET_MISSING_AFTER_MS + 1
        monitor.check()
    assert "250" not in monitor.state["products"] and len(monitor.state["products"]) == 250


# --- first page only -------------------------------------------------------------------------
def page_numbers(store: FakeShopify) -> list[str]:
    return [q["page"] for q in store.feed_requests()]


def test_first_page_only_reads_only_page_one_every_time_the_first_check_included():
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    with serve(store.handle) as base:
        monitor, cap = start(base, first_page_only=True)
        assert any(msg.startswith("First page only: checking the newest 250") and "not seen" in msg
                   for _, msg in cap.logs)
        monitor.check()
        assert page_numbers(store) == ["1"]
        assert len(monitor.state["products"]) == 250 and cap.alerts == []
        assert ("info", "Recorded the newest 250 products — watching them for changes and for new products") \
            in cap.logs
        assert any("First scan: recording the newest products" in msg for _, msg in cap.logs)
        assert cap.status == "Watching Mock & Co for new products and restocks · newest 250 checked each time"
        monitor.check()
        monitor.check()
    assert page_numbers(store) == ["1", "1", "1"]
    assert cap.alerts == []


def test_first_page_only_alerts_restocks_new_sizes_and_new_products_on_page_one():
    store = FakeShopify([make_product(1, available=False), make_product(2)])
    with serve(store.handle) as base:
        monitor, cap = start(base, first_page_only=True)
        monitor.check()
        store.product(1)["variants"][1]["available"] = True                                  # restock
        store.product(2)["variants"].append({"id": 299, "title": "11", "available": True, "price": "150.00"})
        store.products.insert(0, make_product(3, "Fresh Drop"))                               # new product
        monitor.check()
        assert sorted((a.kind, a.title) for a in cap.alerts) == [
            ("new", "Fresh Drop"), ("new_variant", "Air Test 2"), ("restock", "Air Test 1")]
        assert field(next(a for a in cap.alerts if a.kind == "restock"), "Restocked")["value"].startswith("[9]")
        cap.clear()
        monitor.check()
    assert cap.alerts == []  # each change is alerted once


def test_first_page_only_price_and_sold_out_follow_their_toggles():
    store = FakeShopify([make_product(1), make_product(2)])
    with serve(store.handle) as base:
        off, cap_off = start(base, first_page_only=True)
        on, cap_on = start(base, first_page_only=True, alert_price=True, alert_soldout=True)
        off.check()
        on.check()
        for v in store.product(1)["variants"]:
            v["price"] = "99.00"
        for v in store.product(2)["variants"]:
            v["available"] = False
        off.check()
        on.check()
    assert cap_off.alerts == []
    assert sorted(cap_on.kinds()) == ["price", "sold_out"]


def test_first_page_only_product_that_slides_off_page_one_and_returns_unchanged_is_quiet():
    store = FakeShopify([make_product(i) for i in range(1, 251)])
    with serve(store.handle) as base:
        monitor, cap = start(base, first_page_only=True, alert_price=True, alert_soldout=True)
        monitor.check()
        newer = [make_product(9000 + i, f"Drop {i}") for i in range(5)]
        store.products[:0] = newer   # pushes 246-250 down to page 2
        monitor.check()
        assert sorted(a.title for a in cap.alerts) == [f"Drop {i}" for i in range(5)]
        assert cap.kinds() == ["new"] * 5  # nothing for the products pushed off page 1
        # Off page 1 they are remembered with what the comparison needs, not forgotten.
        assert set(monitor.state["products"]["250"]) == {"variants", "last_seen_ms"}
        cap.clear()
        monitor.check()
        assert cap.alerts == []
        del store.products[:5]       # the drop is pulled: 246-250 come back unchanged
        monitor.check()
        assert cap.alerts == []
        assert monitor.state["products"]["250"]["title"] == "Air Test 250"  # full snapshot again
    assert page_numbers(store) == ["1"] * 4


def test_first_page_only_returning_product_is_compared_with_how_it_was_last_seen():
    store = FakeShopify([make_product(i) for i in range(1, 251)])
    store.product(250)["variants"][0]["available"] = False   # size 8 sold out when last seen
    store.product(249)["variants"][0]["available"] = False   # stays sold out
    with serve(store.handle) as base:
        monitor, cap = start(base, first_page_only=True, alert_soldout=True)
        monitor.check()
        store.products[:0] = [make_product(9000 + i) for i in range(2)]  # 249 and 250 slide off page 1
        monitor.check()
        cap.clear()
        # Long gone (past the 30 days "New products only" keeps products for): still remembered.
        monitor.state["products"]["250"]["last_seen_ms"] -= FORGET_MISSING_AFTER_MS * 3
        store.product(250)["variants"][0]["available"] = True     # restocked while off page 1
        del store.products[:2]
        monitor.check()
        assert [(a.kind, a.title) for a in cap.alerts] == [("restock", "Air Test 250")]
        assert field(cap.alerts[0], "Restocked")["value"].startswith("[8]")
        cap.clear()
        monitor.check()
    assert cap.alerts == []


def test_first_page_only_never_reports_a_product_off_page_one_as_sold_out():
    store = FakeShopify([make_product(i) for i in range(1, 251)])
    with serve(store.handle) as base:
        monitor, cap = start(base, first_page_only=True, alert_soldout=True)
        monitor.check()
        store.products.insert(0, make_product(9000))
        for _ in range(3):
            monitor.check()
        # Not even when the store lists fewer products and page 1 is no longer full.
        store.products = store.products[:100]
        monitor.check()
    assert cap.kinds() == ["new"]
    assert not any("missing_since" in snap for snap in monitor.state["products"].values())
    assert len(monitor.state["products"]) == 251


def test_first_page_only_forgets_the_longest_unseen_products_beyond_the_cap(monkeypatch):
    monkeypatch.setattr(shopify, "FIRST_PAGE_REMEMBER_MAX", 255)
    clock = iter(range(1_000_000, 2_000_000, 1000))
    monkeypatch.setattr(shopify, "now_ms", lambda: next(clock))  # one tick per call: no ties
    store = FakeShopify([make_product(i) for i in range(1, 251)])
    with serve(store.handle) as base:
        monitor, _ = start(base, first_page_only=True)
        monitor.check()
        for i in range(10):          # ten checks, each pushing one more product off page 1
            store.products.insert(0, make_product(9000 + i))
            monitor.check()
    known = monitor.state["products"]
    assert len(known) == 255
    # Page 1 is always kept; of the ten that slid off (250 first, 241 last), the five seen
    # least recently are gone.
    assert all(str(p["id"]) in known for p in store.products[:250])
    assert [pid for pid in map(str, range(241, 251)) if pid in known] == ["241", "242", "243", "244", "245"]


def test_saved_configs_without_the_new_key_behave_as_before():
    # Tasks saved by older versions reach the monitor as stored: no first_page_only key.
    store = FakeShopify([make_product(i) for i in range(1, 601)])
    store.product(1)["variants"][0]["available"] = False
    with serve(store.handle) as base:
        new_only_ctx, new_only_cap = make_ctx({"url": base, "new_only": True})
        full_ctx, full_cap = make_ctx({"url": base, "new_only": False, "page_delay_ms": 0})
        bare_ctx, bare_cap = make_ctx({"url": base, "page_delay_ms": 0})
        monitors = [ShopifyMonitor(ctx) for ctx in (new_only_ctx, full_ctx, bare_ctx)]
        pages = []
        for monitor in monitors:
            monitor.setup()
            before = len(store.feed_requests())
            monitor.check()
            pages.append(len(store.feed_requests()) - before)
        store.product(1)["variants"][0]["available"] = True   # a restock on page 1
        store.product(599)["variants"].append({"id": 59999, "title": "12", "available": True, "price": "1"})
        for monitor in monitors:
            monitor.check()
    assert pages == [1, 3, 3]
    assert [m.new_only for m in monitors] == [True, False, False]
    assert not any(m.first_page_only for m in monitors)
    assert new_only_cap.alerts == []
    assert full_cap.kinds() == bare_cap.kinds() == ["restock", "new_variant"]
    # Validating an old config (as editing the task does) adds the key switched off.
    assert ShopifyMonitor.validate({"url": "kith.com", "new_only": True})["first_page_only"] is False


def test_new_products_only_wins_when_both_modes_are_on():
    store = FakeShopify([make_product(1, available=False)])
    with serve(store.handle) as base:
        monitor, cap = start(base, new_only=True, first_page_only=True)
        monitor.check()
        store.product(1)["variants"][0]["available"] = True
        store.products.insert(0, make_product(2))
        monitor.check()
    assert monitor.new_only and not monitor.first_page_only
    assert cap.kinds() == ["new"]
    assert cap.status.startswith("Watching Mock & Co for new products · newest")


def test_max_alerts_caps_one_check_and_says_how_many_were_skipped():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base, max_alerts=2)
        monitor.check()
        store.products += [make_product(i) for i in range(2, 7)]
        monitor.check()
    assert len(cap.alerts) == 2
    assert any("sent the first 2 and skipped 3" in msg for msg in warning_logs(cap))


@pytest.mark.skipif(not HAVE_CURL_CFFI, reason="curl_cffi is not installed")
def test_works_through_curl_cffi():
    store = FakeShopify([make_product(1)])
    with serve(store.handle) as base:
        monitor, cap = start(base, prefer="curl_cffi")
        assert monitor.http.backend == "curl_cffi"
        monitor.check()
        store.products.append(make_product(2))
        monitor.check()
        user_agent = serve.last.hits[-1][2].get("User-Agent", "")
    assert monitor.state["name"] == "Mock & Co"
    assert cap.kinds() == ["new"]
    assert "Chrome" in user_agent   # curl_cffi's own browser headers, not ours
