"""Rockstar Store monitor: config, store-data helpers, change detection and alert
format, all against a fake store on 127.0.0.1 (tests/fake_rockstar.py)."""

from __future__ import annotations

import json

import pytest

from monitorapp.http import HAVE_CURL_CFFI, RateLimited
from monitorapp.monitors import MonitorError
from monitorapp.monitors import rockstar
from monitorapp.monitors.rockstar import (DEFAULT_COLLECTIONS, RockstarMonitor, available, clean_locale,
                                          parse_collections, parse_sitemap, product_name, slug_map,
                                          sku_snapshot, stock_label, title_from_path)
from tests.fake_rockstar import UNLIMITED, FakeRockstar, gta_vi_card, make_sku, merch_card
from tests.helpers import make_ctx, serve

HOODIE, CAP, GAME, DISC, TEE, MUG = "itemHoodie", "itemCap", "itemGtaVi", "2GeJ5aGKMuyuPPYTDq80AY", "itemTee", "itemMug"
COLLECTIONS = "new-arrivals\ngrand-theft-auto-vi-collection"


@pytest.fixture
def store(monkeypatch):
    """A fake store with a few products:

    * new-arrivals: Vice Beach Hoodie (S, M) and Leonida Cap (15 left)
    * grand-theft-auto-vi-collection: the game (digital link-out SKU) and its physical
      discs, which are nested inside the game page's editions
    * two older product pages that only the sitemap lists (Old Mug, Old Tee)
    """
    fake = FakeRockstar()
    fake.add_sku("H-S", HOODIE, "Vice Beach Hoodie - S", size="s", price=89.99)
    fake.add_sku("H-M", HOODIE, "Vice Beach Hoodie - M", size="m", price=89.99)
    fake.add_sku("C-1", CAP, "Leonida Cap", stock=15)
    fake.add_sku("G-PS", GAME, "Grand Theft Auto VI PlayStation First Party Link Out SKU", physical=False, price=0)
    fake.add_sku("D-PS5", DISC, "Grand Theft Auto VI PS5 (US/CA) SKU", price=79.99, drm="PlayStation 5")
    fake.add_sku("D-XBX", DISC, "Grand Theft Auto VI XBX (US/CA) SKU ", price=79.99, drm="Xbox Series X", stock=40)
    fake.add_sku("T-S", TEE, "Old Tee Men's-S")
    fake.add_sku("T-M", TEE, "Old Tee Men's-M")
    fake.add_sku("M-1", MUG, "Old Mug", price=19.99)
    fake.add_collection("new-arrivals", [merch_card(HOODIE, "buy-vice-beach-hoodie"),
                                         merch_card(CAP, "buy-leonida-cap")], [HOODIE, CAP])
    fake.add_collection("grand-theft-auto-vi-collection", [gta_vi_card(GAME, DISC)], [GAME, DISC])
    fake.add_merch_page("buy-vice-beach-hoodie", HOODIE, "Vice Beach Hoodie")
    fake.add_merch_page("buy-leonida-cap", CAP, "Leonida Cap")
    fake.sitemap.append("game/buy-gta-vi")
    fake.add_merch_page("buy-old-mug", MUG, "Old Mug")
    fake.add_merch_page("buy-old-tee", TEE, "Old Tee")
    with serve(fake) as base:
        fake.base = base
        monkeypatch.setattr(RockstarMonitor, "base_url", base)
        monkeypatch.setattr(RockstarMonitor, "retry_backoff_s", (0.0, 0.0))
        yield fake


def start(state: dict | None = None, *, prefer: str = "urllib", **config):
    """Validate a config like the engine does and build a monitor. One extra product
    page per check, so the two sitemap-only pages are visited on alternate checks."""
    cfg = RockstarMonitor.validate({"collections": COLLECTIONS, "request_gap_s": 0, "pdp_per_check": 1, **config})
    ctx, cap = make_ctx(cfg, state, prefer=prefer)
    return RockstarMonitor(ctx), cap


def baselined(**config):
    monitor, cap = start(**config)
    monitor.check()
    assert cap.alerts == []
    cap.clear()
    return monitor, cap


def reload_sitemap_next_check(monitor: RockstarMonitor) -> None:
    monitor.state["last_sitemap_ms"] = 0


def field(alert, name: str) -> str:
    return next(f["value"] for f in alert.fields if f["name"] == name)


def logs(cap, level: str) -> list[str]:
    return [msg for lvl, msg in cap.logs if lvl == level]


# --- config ------------------------------------------------------------------------------
def test_metadata_defaults_and_task_label():
    meta = RockstarMonitor.meta()
    assert (meta["type"], meta["name"], meta["color"], meta["icon"], meta["order"]) == \
        ("rockstar", "Rockstar Store", "#FCAF17", "star", 20)
    assert (meta["default_delay_ms"], meta["min_delay_ms"], meta["supports_proxies"]) == (60_000, 10_000, True)
    keys = [f["key"] for f in meta["fields"]]
    assert "url" not in keys and "base_url" not in keys
    assert {f["key"] for f in meta["fields"] if f["advanced"]} == {
        "locale", "collections", "sitemap_interval_s", "pdp_per_check", "request_gap_s", "baseline_full"}

    cfg = RockstarMonitor.validate({})
    toggles = {k: cfg[k] for k in ("alert_new", "alert_variant", "alert_new_page", "alert_restock",
                                   "alert_low_stock", "alert_price", "alert_soldout", "include_digital",
                                   "baseline_full")}
    assert toggles == {"alert_new": True, "alert_variant": True, "alert_new_page": True, "alert_restock": True,
                       "alert_low_stock": True, "alert_price": True, "alert_soldout": False,
                       "include_digital": False, "baseline_full": False}
    assert cfg["collections"].splitlines() == list(DEFAULT_COLLECTIONS)
    assert (cfg["locale"], cfg["low_stock_threshold"], cfg["sitemap_interval_s"], cfg["pdp_per_check"],
            cfg["request_gap_s"]) == ("en", 10, 600, 3, 1.5)
    assert RockstarMonitor.target_label(cfg) == "store.rockstargames.com"
    assert RockstarMonitor.default_task_name(cfg) == "Rockstar Store · store.rockstargames.com"
    assert RockstarMonitor.target_label({"locale": "de"}) == "store.rockstargames.com · de"


def test_validate_cleans_up_collections():
    typed = ("https://store.rockstargames.com/new-arrivals\r\n /de/holiday-sale/ , gta-new-arrivals.json\n"
             "new-arrivals\n\n")
    cfg = RockstarMonitor.validate({"collections": typed})
    assert cfg["collections"] == "new-arrivals\nholiday-sale\ngta-new-arrivals"


@pytest.mark.parametrize("typed, message", [
    ("", "at least one collection"),
    ("  \n ", "at least one collection"),
    ("new arrivals", "“new arrivals” isn't a collection name"),
])
def test_validate_rejects_bad_collections(typed, message):
    with pytest.raises(ValueError, match=message):
        parse_collections(typed)


def test_validate_locale_and_numbers():
    assert clean_locale("") == "en"
    assert clean_locale(" DE ") == "de"
    assert clean_locale("pt-br") == "pt-BR"
    with pytest.raises(ValueError, match="language code"):
        RockstarMonitor.validate({"locale": "english please"})
    with pytest.raises(ValueError, match="at least 1"):
        RockstarMonitor.validate({"low_stock_threshold": 0})
    with pytest.raises(ValueError, match="at least 60"):
        RockstarMonitor.validate({"sitemap_interval_s": 30})
    assert RockstarMonitor.validate({"low_stock_threshold": "5", "request_gap_s": "2"})["request_gap_s"] == 2.0


# --- store data helpers ---------------------------------------------------------------------
@pytest.mark.parametrize("titles, expected", [
    (["Vice Beach Hoodie - S", "Vice Beach Hoodie - M"], "Vice Beach Hoodie"),
    (["X Tee Men's-S", "X Tee Men's-M"], "X Tee"),
    (["Women’s Baddie Tee - XS", "Women’s Baddie Tee - S"], "Women’s Baddie Tee"),
    # The old monitor cut at the first " - " and got "Grand Theft Auto IV".
    (["Grand Theft Auto IV - White Angels of Death Tee - S", "Grand Theft Auto IV - White Angels of Death Tee - M"],
     "Grand Theft Auto IV - White Angels of Death Tee"),
    (["Track Jacket - XL", "Track Jacket - XXL"], "Track Jacket"),
    (["Grand Theft Auto VI PS5 (US/CA) SKU", "Grand Theft Auto VI XBX (US/CA) SKU"], "Grand Theft Auto VI"),
    (["Cap", "Cup"], "Cap"),
    (["Only One Title"], "Only One Title"),
    (["", "Untitled Tee"], "Untitled Tee"),
    ([], "Unnamed product"),
])
def test_product_name(titles, expected):
    assert product_name(titles) == expected


def test_slug_map_links_cards_and_items_nested_in_product_pages():
    props = {
        "page": {"__typename": "CollectionPage", "layoutCollection": {"items": [
            {"merchProductsCollection": {"items": [merch_card("hoodie", "buy-vice-beach-hoodie")]}},
            gta_vi_card("game", "disc"),
            # Not a product page: whatever is nested in it stays unmapped.
            {"__typename": "Banner", "slug": "promo", "item": {"sys": {"id": "banner-item"}},
             "children": [{"sys": {"id": "orphan"}}]},
            # Junk that must not crash the walk.
            {"__typename": "MerchandiseProductDetailPage", "slug": None, "item": {"sys": "x"}, "sys": None},
        ]}},
        "skus": {"hoodie": [{}], "game": [{}], "disc": [{}], "orphan": [{}]},
    }
    assert slug_map(props) == {"hoodie": "merchandise/buy-vice-beach-hoodie", "game": "game/buy-gta-vi",
                               "disc": "game/buy-gta-vi"}
    assert slug_map({"page": None, "skus": None}) == {}


def test_sku_snapshot_available_and_stock_label():
    snap = sku_snapshot(make_sku("s1", "i1", "  Cap  ", stock=7, size="m"))
    assert (snap["title"], snap["size"], snap["physical"], snap["stock"], snap["cur"]) == ("Cap", "m", True, 7, "USD")
    assert available(snap) and stock_label(snap) == "7 left (LOW)"
    assert stock_label(snap, threshold=5) == "7 left"
    assert stock_label({**snap, "stock": UNLIMITED}) == "in stock"
    assert stock_label({**snap, "stock": 0}) == "out of stock" and not available({**snap, "stock": 0})
    assert stock_label({**snap, "stock": None}) == "out of stock"
    assert not available({**snap, "visible": False})
    assert not available({**snap, "purchasable": False})
    assert not available({**snap, "state": 2})
    digital = sku_snapshot(make_sku("d1", "i2", "Game", physical=False))
    assert stock_label(digital) == "digital" and available(digital)
    # The site treats a SKU without a "visible" flag as visible.
    raw = make_sku("s2", "i1", "Cap")
    del raw["visible"]
    assert sku_snapshot(raw)["visible"] is True


def test_parse_sitemap_and_page_titles():
    xml = ("<urlset><url><loc>http://store.rockstargames.com/merchandise/buy-b</loc></url>"
           "<url><loc> https://store.rockstargames.com/game/buy-gta-vi </loc></url>"
           "<url><loc>http://store.rockstargames.com/de/merchandise/buy-b</loc></url>"
           "<url><loc>http://store.rockstargames.com/merchandise/buy-a</loc></url>"
           "<url><loc>http://store.rockstargames.com/new-arrivals</loc></url>"
           "<url><loc>http://other.example/merchandise/buy-c</loc></url></urlset>")
    assert parse_sitemap(xml, "store.rockstargames.com") == ["game/buy-gta-vi", "merchandise/buy-a",
                                                             "merchandise/buy-b"]
    assert title_from_path("merchandise/buy-vice-beach-hoodie") == "Vice Beach Hoodie"
    assert title_from_path("game/buy-gta-vi") == "GTA VI"
    assert title_from_path("merchandise/rdr2-poster") == "RDR2 Poster"


# --- baseline ---------------------------------------------------------------------------------
def test_first_check_is_a_silent_baseline(store):
    monitor, cap = start()
    monitor.check()
    assert cap.alerts == []
    assert "Baseline: 5 products, 7 SKUs, 6 physical in stock · alerts are on from the next check" in logs(cap, "info")
    assert cap.status == "Watching 4 products · 4 in stock"
    assert cap.dirty and monitor.state["baseline_done"] and monitor.state["build_id"] == "build-1"
    assert monitor.state["items"][DISC]["path"] == "game/buy-gta-vi"
    assert store.data_requests("merchandise/buy-old-mug") == 1   # one sitemap-only page per check

    data_headers = [{k.lower(): v for k, v in headers.items()}
                    for _method, path, headers in serve.last.hits if path.startswith("/_next/data/")]
    assert data_headers and all(h.get("x-nextjs-data") == "1" and "application/json" in h.get("accept", "")
                                for h in data_headers)

    monitor.check()
    assert cap.alerts == [] and logs(cap, "warning") == []


def test_state_survives_a_restart(store):
    monitor, _ = baselined()
    saved = json.loads(json.dumps(monitor.state))   # what the engine writes to disk
    monitor, cap = start(saved)
    monitor.check()
    assert cap.alerts == [] and not any(m.startswith("Baseline") for m in logs(cap, "info"))
    store.sku("C-1")["salePrice"] = 24.99
    monitor.check()
    assert cap.kinds() == ["price"]


def test_full_first_scan_loads_every_sitemap_page(store):
    monitor, cap = start(baseline_full=True)
    monitor.check()
    assert store.data_requests("merchandise/buy-old-mug") == 1 and store.data_requests("merchandise/buy-old-tee") == 1
    assert TEE in monitor.state["items"] and cap.alerts == []


# --- new products and pages -----------------------------------------------------------------
def test_old_pages_found_later_are_silent_but_new_pages_alert(store):
    monitor, cap = baselined()
    monitor.check()   # visits Old Tee: in the sitemap since the baseline, so not new
    assert store.data_requests("merchandise/buy-old-tee") == 1
    assert TEE in monitor.state["items"] and cap.alerts == []

    store.add_sku("J-S", "itemJacket", "Night Jacket - S", price=120, stock=4, size="s")
    store.add_sku("J-M", "itemJacket", "Night Jacket - M", price=120, size="m")
    store.add_merch_page("buy-night-jacket", "itemJacket", "Night Jacket")
    reload_sitemap_next_check(monitor)
    monitor.check()
    assert cap.kinds() == ["new"]   # no "new variant" per size, no "new page" as well
    alert = cap.alerts[0]
    assert alert.title == "Night Jacket"
    assert alert.url == f"{store.base}/merchandise/buy-night-jacket"
    assert alert.image == "https://images.ctfassets.net/h1rqp7q66d54/abc/box.jpg"
    assert alert.price == "USD 120.00"
    assert alert.description == "Night Jacket - S: USD 120.00 - 4 left (LOW)\nNight Jacket - M: USD 120.00 - in stock"
    assert field(alert, "Stock") == "2/2 in stock" and field(alert, "Sizes") == "S, M"
    assert alert.key == "itemJacket:new" and alert.store == "Rockstar Store"

    monitor.check()
    reload_sitemap_next_check(monitor)
    monitor.check()
    assert cap.kinds() == ["new"]   # nothing repeats


def test_product_on_new_arrivals_before_the_sitemap_lists_it(store):
    monitor, cap = baselined()
    store.add_sku("S-1", "itemSurprise", "Surprise Jacket - S", size="s")
    store.add_sku("S-2", "itemSurprise", "Surprise Jacket - M", size="m")
    store.add_to_collection("new-arrivals", merch_card("itemSurprise", "buy-surprise-jacket"), "itemSurprise")
    monitor.check()
    assert cap.kinds() == ["new"]
    assert cap.alerts[0].title == "Surprise Jacket"
    assert cap.alerts[0].url == f"{store.base}/merchandise/buy-surprise-jacket"

    # The sitemap catches up later: no second alert, and the page isn't loaded for nothing.
    store.add_merch_page("buy-surprise-jacket", "itemSurprise", "Surprise Jacket")
    reload_sitemap_next_check(monitor)
    monitor.check()
    assert cap.kinds() == ["new"]
    assert store.data_requests("merchandise/buy-surprise-jacket") == 0


def test_new_sitemap_page_without_product_data(store):
    monitor, cap = baselined()
    store.sitemap.append("merchandise/buy-mystery-drop")   # listed, but its page isn't up yet
    reload_sitemap_next_check(monitor)
    monitor.check()
    assert cap.kinds() == ["new"]
    alert = cap.alerts[0]
    assert alert.title == "Mystery Drop"
    assert alert.description == "New product page in the sitemap — no product data yet"
    assert alert.url == f"{store.base}/merchandise/buy-mystery-drop"
    assert alert.key == "merchandise/buy-mystery-drop:new" and alert.image == ""
    monitor.check()
    assert len(cap.alerts) == 1


def test_new_page_toggle_and_keywords(store):
    monitor, cap = baselined(alert_new_page=False)
    store.sitemap.append("merchandise/buy-mystery-drop")
    reload_sitemap_next_check(monitor)
    monitor.check()
    assert cap.alerts == []

    store.sitemap.remove("merchandise/buy-mystery-drop")
    monitor, cap = baselined(keywords="hoodie")
    store.sitemap += ["merchandise/buy-mystery-drop", "merchandise/buy-gator-hoodie"]
    reload_sitemap_next_check(monitor)
    monitor.check()
    assert [a.title for a in cap.alerts] == ["Gator Hoodie"]


SITEMAP_WAIT = ("The sitemap didn't load, so alerts stay off until it does (or for at most 2 more checks): "
                "old products could otherwise look new")


def test_sitemap_failing_at_the_baseline_does_not_cause_false_alerts_later(store):
    store.fail["/sitemap.xml"] = [500, 500, 500]
    monitor, cap = start()
    monitor.check()
    assert cap.alerts == [] and logs(cap, "warning") == [
        "Couldn't load the sitemap: HTTP 500 (tried 3 times). Trying again later.", SITEMAP_WAIT]
    assert not monitor.state.get("baseline_done")
    for _ in range(3):   # the sitemap is retried straight away, then both old pages in rotation
        monitor.check()
    assert monitor.state["baseline_done"] and "baseline_tries" not in monitor.state
    assert {MUG, TEE} <= set(monitor.state["items"]) and cap.alerts == []


def test_sitemap_and_a_collection_failing_at_the_baseline_cause_no_false_new_products(store):
    store.fail["/sitemap.xml"] = [500] * 3
    store.fail["/_next/data/build-1/en/grand-theft-auto-vi-collection.json"] = [500] * 3
    monitor, cap = start()
    monitor.check()
    assert DISC not in monitor.state["items"]
    monitor.check()   # both load: the discs are old news, recorded as part of the baseline
    monitor.check()
    assert DISC in monitor.state["items"] and monitor.state["baseline_done"]
    assert cap.alerts == []


def test_a_sitemap_that_never_loads_holds_the_baseline_for_a_few_checks_only(store):
    store.fail["/sitemap.xml"] = [404] * 10
    monitor, cap = start()
    monitor.check()
    monitor.check()
    assert not monitor.state.get("baseline_done")
    monitor.check()
    assert monitor.state["baseline_done"]
    assert store.requests.count("/sitemap.xml") == 3   # retried on every check until then
    assert logs(cap, "warning").count(SITEMAP_WAIT) == 1


def test_new_page_found_in_a_check_cut_short_is_announced_next_check(store):
    monitor, cap = baselined()
    store.sitemap.append("merchandise/buy-mystery-drop")
    store.fail["/_next/data/build-1/en/new-arrivals.json"] = [429]
    reload_sitemap_next_check(monitor)
    with pytest.raises(RateLimited):
        monitor.check()
    monitor.check()
    assert [a.title for a in cap.alerts] == ["Mystery Drop"]


def test_a_drop_bigger_than_one_check_loads_the_rest_next_check_without_false_alerts(store):
    monitor, cap = baselined(pdp_per_check=0)   # no rotation, so only the new-page loads count
    slugs = [f"buy-drop-item-{n:02d}" for n in range(25)]
    for n, slug in enumerate(slugs):
        store.add_sku(f"DROP-{n}", f"itemDrop{n:02d}", f"Drop Item {n:02d}")
        store.add_merch_page(slug, f"itemDrop{n:02d}", f"Drop Item {n:02d}")
    reload_sitemap_next_check(monitor)
    monitor.check()
    loaded = [s for s in slugs if store.data_requests(f"merchandise/{s}")]
    assert len(loaded) == rockstar.NEW_PAGES_FETCHED_PER_CHECK == 20
    assert cap.kinds() == ["new"] * 20
    assert all(a.description != "New product page in the sitemap — no product data yet" for a in cap.alerts)
    assert len(monitor.state["new_pages"]) == 5

    cap.clear()
    monitor.check()
    assert all(store.data_requests(f"merchandise/{s}") == 1 for s in slugs)
    assert sorted(a.title for a in cap.alerts) == [f"Drop Item {n:02d}" for n in range(20, 25)]
    assert cap.kinds() == ["new"] * 5 and monitor.state["new_pages"] == []
    monitor.check()
    assert len(cap.alerts) == 5


# --- stock and price changes --------------------------------------------------------------
def test_new_variant(store):
    monitor, cap = baselined()
    store.add_sku("H-L", HOODIE, "Vice Beach Hoodie - L", size="l", price=89.99, stock=3)
    monitor.check()
    assert cap.kinds() == ["new_variant"]
    alert = cap.alerts[0]
    assert alert.title == "Vice Beach Hoodie"
    assert alert.url == f"{store.base}/merchandise/buy-vice-beach-hoodie"
    assert alert.description == "L: USD 89.99 - 3 left (LOW)"
    assert field(alert, "Stock") == "3/3 in stock"
    assert alert.key == f"{HOODIE}:new_variant" and alert.image.startswith("https://")


def test_restock_and_sold_out(store):
    store.sku("H-S")["stockAvailable"] = 0
    monitor, cap = baselined()
    store.sku("H-S")["stockAvailable"] = UNLIMITED
    monitor.check()
    assert cap.kinds() == ["restock"]
    alert = cap.alerts[0]
    assert (alert.title, alert.price) == ("Vice Beach Hoodie", "USD 89.99")
    assert alert.description == "S: USD 89.99 - in stock, was: out of stock"
    assert alert.image == "https://images.ctfassets.net/h1rqp7q66d54/abc/box.jpg"
    assert alert.key == f"{HOODIE}:restock" and field(alert, "Stock") == "2/2 in stock"

    store.sku("H-S")["stockAvailable"] = 0
    monitor.check()
    assert cap.kinds() == ["restock"]   # sold-out alerts are off by default

    monitor, cap = baselined(alert_soldout=True)
    store.sku("H-M")["purchasable"] = False
    monitor.check()
    assert cap.kinds() == ["sold_out"]
    assert cap.alerts[0].description == "M: not available" and cap.alerts[0].image == ""


def test_a_restock_in_several_sizes_is_one_alert(store):
    for size in ("S", "M", "L", "XL", "2X", "3X"):
        store.add_sku(f"J-{size}", "itemJersey", f"Manatees Football Jersey - {size}", size=size.lower(),
                      price=65, stock=0)
    store.add_to_collection("new-arrivals", merch_card("itemJersey", "buy-manatees-football-jersey"), "itemJersey")
    monitor, cap = baselined()
    for size in ("S", "M", "L", "XL", "2X", "3X"):
        store.sku(f"J-{size}")["stockAvailable"] = 4 if size == "XL" else UNLIMITED
    monitor.check()
    [alert] = cap.alerts
    assert (alert.kind, alert.title, alert.key) == ("restock", "Manatees Football Jersey", "itemJersey:restock")
    assert alert.url == f"{store.base}/merchandise/buy-manatees-football-jersey"
    assert alert.description.splitlines() == [
        "S: USD 65.00 - in stock, was: out of stock", "M: USD 65.00 - in stock, was: out of stock",
        "L: USD 65.00 - in stock, was: out of stock", "XL: USD 65.00 - 4 left (LOW), was: out of stock",
        "2X: USD 65.00 - in stock, was: out of stock", "3X: USD 65.00 - in stock, was: out of stock"]
    assert field(alert, "Stock") == "6/6 in stock"


def test_physical_disc_nested_in_the_game_page_links_to_it(store):
    """The GTA VI discs used to link to the homepage (lesson 7)."""
    store.sku("D-PS5")["stockAvailable"] = 0
    monitor, cap = baselined()
    store.sku("D-PS5")["stockAvailable"] = UNLIMITED
    monitor.check()
    alert = cap.alerts[0]
    assert alert.url == f"{store.base}/game/buy-gta-vi"
    assert field(alert, "Platform") == "PlayStation 5"


def test_price_change(store):
    monitor, cap = baselined()
    store.sku("C-1").update(salePrice=24.99, originalPrice=29.99)
    for sku in ("H-S", "H-M"):
        store.sku(sku)["salePrice"] = 79.99
    monitor.check()
    assert cap.kinds() == ["price", "price"]
    hoodie, cap_alert = cap.alerts
    assert (hoodie.title, hoodie.key) == ("Vice Beach Hoodie", f"{HOODIE}:price")
    assert hoodie.description == "S: USD 89.99 -> 79.99 (orig 89.99)\nM: USD 89.99 -> 79.99 (orig 89.99)"
    assert cap_alert.description == "USD 29.99 -> 24.99 (orig 29.99)"
    assert cap_alert.price == "USD 24.99" and cap_alert.image == "" and cap_alert.key == f"{CAP}:price"


def test_no_price_alert_for_sizes_sold_out_before_and_after(store):
    store.sku("H-S")["stockAvailable"] = 0
    monitor, cap = baselined()
    store.sku("H-S")["salePrice"] = 59.99   # sold out: nobody can buy it at either price
    monitor.check()
    assert cap.alerts == []
    store.sku("H-M")["salePrice"] = 59.99
    monitor.check()
    assert [a.description for a in cap.alerts] == ["M: USD 89.99 -> 59.99 (orig 89.99)"]


def test_a_store_wide_sale_is_one_alert_and_restocks_still_get_through(store, monkeypatch):
    monkeypatch.setattr(rockstar, "MAX_ALERTS_PER_CHECK", 3)
    for n in range(25):
        poster = f"itemPoster{n}"
        store.add_sku(f"P-{n}", poster, f"Poster {n:02d}", price=20)
        store.add_to_collection("new-arrivals", merch_card(poster, f"buy-poster-{n}"), poster)
    store.sku("D-XBX")["stockAvailable"] = 0
    monitor, cap = baselined()
    for n in range(25):
        store.sku(f"P-{n}")["salePrice"] = 15
    store.sku("H-S")["salePrice"] = 69.99
    store.sku("D-XBX")["stockAvailable"] = 9   # found after the sale, on the last collection
    monitor.check()
    assert [(a.kind, a.title) for a in cap.alerts] == [("restock", "Grand Theft Auto VI"),
                                                         ("price", "Price changes on 26 products")]
    summary = cap.alerts[1]
    assert summary.key == "price-summary" and summary.url == f"{store.base}/"
    lines = summary.description.splitlines()
    assert lines[0] == (f"[Vice Beach Hoodie]({store.base}/merchandise/buy-vice-beach-hoodie): "
                        "USD 89.99 -> 69.99 (orig 89.99)")
    assert len(lines) == 21 and lines[-1] == "… +6 more"
    assert logs(cap, "warning") == []


def test_changes_found_before_a_check_fails_are_still_sent(store):
    store.sku("H-S")["stockAvailable"] = 0
    monitor, cap = baselined()
    store.sku("H-S")["stockAvailable"] = 5
    store.fail["/_next/data/build-1/en/grand-theft-auto-vi-collection.json"] = [429]
    with pytest.raises(RateLimited):
        monitor.check()
    assert cap.kinds() == ["restock"]


def test_low_stock_fires_once_per_dip(store):
    monitor, cap = baselined()          # Leonida Cap: 15 left, threshold 10, re-arms above 20

    def stock(n: int) -> list[str]:
        store.sku("C-1")["stockAvailable"] = n
        cap.clear()
        monitor.check()
        return [a.description for a in cap.alerts]

    assert stock(10) == ["10 left (LOW), was: 15 left"]
    assert cap.alerts[0].kind == "low_stock" and cap.alerts[0].image.startswith("https://")
    assert stock(11) == []              # the bounce from lesson 6 ...
    assert "Stock went up for Leonida Cap: 10 left (LOW) → 11 left" in logs(cap, "info")
    assert stock(10) == []              # ... no longer pings again
    assert stock(9) == []
    assert stock(18) == [] and stock(10) == []   # not recovered enough to re-arm
    assert stock(25) == []
    assert stock(7) == ["7 left (LOW), was: 25 left"]
    assert stock(UNLIMITED) == []
    assert stock(8) == ["8 left (LOW), was: in stock"]
    assert stock(0) == []               # sold out (alert off by default) re-arms it
    assert stock(30) == ["USD 29.99 - 30 left, was: out of stock"]   # the restock
    assert stock(5) == ["5 left (LOW), was: 30 left"]


def test_low_stock_threshold_and_toggle(store):
    monitor, cap = baselined(low_stock_threshold=20)
    store.sku("C-1")["stockAvailable"] = 14
    monitor.check()
    assert cap.alerts == []   # was already under 20 at the baseline

    monitor, cap = baselined(alert_low_stock=False)
    store.sku("D-XBX")["stockAvailable"] = 10
    monitor.check()
    assert cap.alerts == []


# --- cart holds ------------------------------------------------------------------------------
MINUTE = 60_000


@pytest.fixture
def clock(monkeypatch):
    """The monitor's clock (ms), moved forward by hand: ``clock.now += 30 * MINUTE``."""
    class Clock:
        now = 1_797_500_000_000
    monkeypatch.setattr(rockstar, "now_ms", lambda: Clock.now)
    return Clock


def flip(monitor, store, clock, sku: str, stock: int, minutes: float) -> None:
    """Wait ``minutes``, set the SKU's stock and run a check."""
    clock.now += int(minutes * MINUTE)
    store.sku(sku)["stockAvailable"] = stock
    monitor.check()


def test_a_unit_flapping_in_and_out_of_carts_is_one_cart_hold_alert(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined()
    flip(monitor, store, clock, "H-S", 0, 20)    # someone puts the last one in their cart
    assert cap.alerts == []                       # sold-out alerts are off by default
    flip(monitor, store, clock, "H-S", 1, 40)    # the hold expires: it's back
    [alert] = cap.alerts
    assert (alert.kind, alert.kind_label, alert.key) == ("cart_hold", "Cart hold", f"{HOODIE}:cart_hold")
    assert alert.description == "S: USD 89.99 - 1 in stock (cart hold), was: out of stock"
    assert field(alert, "Stock") == "2/2 in stock" and alert.image.startswith("https://")
    assert "cart" in field(alert, "Note")
    for _ in range(6):                            # the same unit, hour after hour
        flip(monitor, store, clock, "H-S", 0, 25)
        flip(monitor, store, clock, "H-S", 1, 35)
    assert len(cap.alerts) == 1


def test_a_cart_hold_alerts_again_after_an_hour_without_flips(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined()
    flip(monitor, store, clock, "H-S", 0, 5)
    flip(monitor, store, clock, "H-S", 1, 30)
    flip(monitor, store, clock, "H-S", 0, 50)
    flip(monitor, store, clock, "H-S", 1, 59)    # every flip restarts the hour ...
    assert cap.kinds() == ["cart_hold"]
    flip(monitor, store, clock, "H-S", 0, 59)
    flip(monitor, store, clock, "H-S", 1, 61)    # ... and this one came after 61 quiet minutes
    assert cap.kinds() == ["cart_hold", "cart_hold"]


def test_pages_disagreeing_in_one_check_is_a_cart_hold_with_matching_numbers(store, clock):
    store.add_to_collection("grand-theft-auto-vi-collection", merch_card(HOODIE, "buy-vice-beach-hoodie"), HOODIE)
    store.sku("H-S")["stockAvailable"] = 0
    monitor, cap = baselined(alert_soldout=True)
    # New Arrivals shows the unit, the GTA VI collection (loaded seconds later) doesn't.
    store.page_overrides["grand-theft-auto-vi-collection"] = {"H-S": {"stockAvailable": 0}}
    flip(monitor, store, clock, "H-S", 1, 5)
    [alert] = cap.alerts
    assert alert.kind == "cart_hold"
    assert alert.description == "S: USD 89.99 - 1 in stock (cart hold), was: out of stock"
    assert field(alert, "Stock") == "2/2 in stock"
    flip(monitor, store, clock, "H-S", 1, 1)     # still flickering: nothing new
    store.page_overrides.clear()
    flip(monitor, store, clock, "H-S", 0, 2)     # gone again: no sold-out noise either
    flip(monitor, store, clock, "H-S", 1, 30)
    assert cap.kinds() == ["cart_hold"]


def test_sold_out_alerts_are_muted_while_a_cart_hold_flaps(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined(alert_soldout=True)
    flip(monitor, store, clock, "H-S", 0, 5)     # a real sell-out as far as anyone can tell
    flip(monitor, store, clock, "H-S", 1, 30)
    for _ in range(3):
        flip(monitor, store, clock, "H-S", 0, 20)
        flip(monitor, store, clock, "H-S", 1, 20)
    assert cap.kinds() == ["sold_out", "cart_hold"]


def test_a_real_restock_gets_through_a_cart_hold_at_once(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined()
    flip(monitor, store, clock, "H-S", 0, 5)
    flip(monitor, store, clock, "H-S", 1, 30)
    flip(monitor, store, clock, "H-S", 0, 10)
    flip(monitor, store, clock, "H-S", 25, 10)
    assert cap.kinds() == ["cart_hold", "restock"]
    assert cap.alerts[1].description == "S: USD 89.99 - 25 left, was: out of stock"
    assert cap.alerts[1].kind_label == "Restock"


def test_a_small_restock_with_no_recent_stock_is_a_restock(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined()
    flip(monitor, store, clock, "H-S", 0, 5)
    flip(monitor, store, clock, "H-S", 1, 3 * 60)   # out of stock for three hours
    assert cap.kinds() == ["restock"]
    assert cap.alerts[0].description == "S: USD 89.99 - 1 left (LOW), was: out of stock"

    store.sku("C-1")["stockAvailable"] = 0          # never seen in stock at all
    monitor, cap = baselined()
    flip(monitor, store, clock, "C-1", 2, 5)
    assert cap.kinds() == ["restock"]


def test_cart_hold_alerts_use_the_restock_toggle(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined(alert_restock=False)
    flip(monitor, store, clock, "H-S", 0, 5)
    flip(monitor, store, clock, "H-S", 1, 30)
    assert cap.alerts == []


def test_cart_hold_mute_survives_a_restart(store, clock):
    store.sku("H-S")["stockAvailable"] = 1
    monitor, cap = baselined()
    flip(monitor, store, clock, "H-S", 0, 5)
    flip(monitor, store, clock, "H-S", 1, 30)
    assert cap.kinds() == ["cart_hold"]
    flip(monitor, store, clock, "H-S", 0, 20)
    saved = json.loads(json.dumps(monitor.state))   # what the engine writes to disk
    monitor, cap = start(saved)
    flip(monitor, store, clock, "H-S", 1, 20)
    flip(monitor, store, clock, "H-S", 0, 20)
    flip(monitor, store, clock, "H-S", 1, 20)
    assert cap.alerts == []


# --- filters --------------------------------------------------------------------------------
def test_digital_items_are_ignored_unless_included(store):
    store.pages["game/buy-old-game"] = {"page": {}, "items": []}
    store.sitemap.append("game/buy-old-game")
    monitor, cap = baselined()
    store.sku("G-PS").update(salePrice=69.99)
    store.add_sku("G-XB", GAME, "Grand Theft Auto VI Xbox Link Out SKU", physical=False, price=0)
    store.add_sku("R-1", "itemRdr", "Red Dead Redemption 2 Digital", physical=False, price=59.99)
    store.add_to_collection("grand-theft-auto-vi-collection",
                            {"__typename": "ProductDetailPage", "slug": "buy-rdr2", "item": {"sys": {"id": "itemRdr"}}},
                            "itemRdr")
    for _ in range(3):
        monitor.check()
    assert cap.alerts == [] and store.data_requests("game/buy-old-game") == 0

    monitor, cap = baselined(include_digital=True)
    store.sku("G-PS").update(salePrice=59.99)
    store.add_sku("G-PC", GAME, "Grand Theft Auto VI PC SKU", physical=False, price=59.99)
    monitor.check()
    assert sorted(cap.kinds()) == ["new_variant", "price"]
    for _ in range(3):
        monitor.check()
    assert store.data_requests("game/buy-old-game") >= 1   # game pages join the rotation


def test_keywords_filter_alerts(store):
    for sku in ("H-S", "C-1"):
        store.sku(sku)["stockAvailable"] = 0
    monitor, cap = baselined(keywords="hoodie, -xl")
    for sku in ("H-S", "C-1"):
        store.sku(sku)["stockAvailable"] = 5
    store.add_sku("H-XL", HOODIE, "Vice Beach Hoodie - XL", size="xl")
    monitor.check()
    assert [(a.kind, a.title, a.description) for a in cap.alerts] == [
        ("restock", "Vice Beach Hoodie", "S: USD 89.99 - 5 left (LOW), was: out of stock")]


# --- HTTP behaviour ---------------------------------------------------------------------------
def test_new_build_id_is_picked_up_after_a_404(store):
    store.sku("C-1")["stockAvailable"] = 0
    monitor, cap = baselined()
    homepage_before = store.homepage_requests()
    store.build_id = "build-2"          # the site was redeployed
    store.sku("C-1")["stockAvailable"] = 3
    monitor.check()
    assert cap.kinds() == ["restock"]
    assert logs(cap, "warning") == []
    assert "The store was updated (site version build-1 → build-2)" in logs(cap, "info")
    assert monitor.state["build_id"] == "build-2"
    assert store.homepage_requests() == homepage_before + 1


def test_a_removed_collection_is_skipped_without_reloading_the_homepage_every_check(store):
    monitor, cap = baselined()
    del store.collections["grand-theft-auto-vi-collection"]
    homepage_before = store.homepage_requests()
    monitor.check()
    assert store.homepage_requests() == homepage_before + 1   # once, to rule out a redeploy
    assert len(logs(cap, "warning")) == 1 and "wasn't found" in logs(cap, "warning")[0]
    monitor.check()
    monitor.check()
    assert store.homepage_requests() == homepage_before + 1
    assert len(logs(cap, "warning")) == 1


def test_rate_limit_goes_to_the_engine(store):
    monitor, _ = baselined()
    store.fail["/_next/data/build-1/en/new-arrivals.json"] = [429]
    with pytest.raises(RateLimited):
        monitor.check()


def test_server_error_on_one_collection_does_not_fail_the_check(store):
    store.sku("H-S")["stockAvailable"] = 0
    monitor, cap = baselined()
    store.fail["/_next/data/build-1/en/grand-theft-auto-vi-collection.json"] = [500, 502, 503]
    store.sku("H-S")["stockAvailable"] = 9
    monitor.check()
    assert cap.kinds() == ["restock"]
    assert logs(cap, "warning") == ["Couldn't load the “grand-theft-auto-vi-collection” collection: HTTP 503 "
                                    "(tried 3 times). Skipping it this check."]
    assert store.data_requests("grand-theft-auto-vi-collection") == 1 + 3   # baseline + three tries

    # One failure is retried quietly.
    cap.clear()
    store.fail["/_next/data/build-1/en/new-arrivals.json"] = [500]
    monitor.check()
    assert logs(cap, "warning") == []


def test_every_collection_failing_fails_the_check(store):
    monitor, _ = baselined()
    for slug in ("new-arrivals", "grand-theft-auto-vi-collection"):
        store.fail[f"/_next/data/build-1/en/{slug}.json"] = [500] * 3
    with pytest.raises(MonitorError, match="Couldn't load any collection"):
        monitor.check()


def test_rotation_keeps_revisiting_pages_no_collection_shows(store):
    store.sku("M-1")["stockAvailable"] = 0
    monitor, cap = baselined()          # visits Old Mug
    store.sku("M-1")["stockAvailable"] = 4
    monitor.check()                     # visits Old Tee
    assert cap.alerts == []
    monitor.check()                     # back to Old Mug
    assert cap.kinds() == ["restock"]
    assert cap.alerts[0].url == f"{store.base}/merchandise/buy-old-mug"


def test_alerts_per_check_are_capped(store, monkeypatch):
    monkeypatch.setattr(rockstar, "MAX_ALERTS_PER_CHECK", 2)
    monitor, cap = baselined()
    for sku in ("H-S", "C-1", "D-XBX"):
        store.sku(sku)["salePrice"] = 9.99
    monitor.check()
    assert len(cap.alerts) == 2
    assert "1 more changes were found in this check but not sent" in logs(cap, "warning")[0]


@pytest.mark.skipif(not HAVE_CURL_CFFI, reason="curl_cffi is not installed")
def test_works_through_curl_cffi(store):
    monitor, cap = start(prefer="curl_cffi")
    assert monitor.http.backend == "curl_cffi"
    monitor.check()
    store.sku("C-1")["salePrice"] = 19.99
    monitor.check()
    assert cap.kinds() == ["price"] and logs(cap, "warning") == []
