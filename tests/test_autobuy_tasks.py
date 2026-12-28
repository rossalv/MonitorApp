"""Auto-buy once, from a restock at a (fake) store to one quick task at a (fake) Valor:
real engine, real Shopify monitor, counted requests."""

from __future__ import annotations

import json
import time

import pytest

from monitorapp import autobuy
from monitorapp.engine import ApiError
from monitorapp.monitors.shopify import ShopifyMonitor
from tests.fake_shopify import FakeShopify, make_product
from tests.fake_valor import fake_valor
from tests.helpers import serve
from tests.test_core import (closed_port, data_dir, dummy, eng, fake_discord, make_engine, task_logs,  # noqa: F401
                             wait_for)
from tests.test_shopify import start

SIZE_9 = "101"  # product 1's second size (see make_product)


class Shop:
    """A fake store with product 1 in sizes 8, 9, 10, sold out until told otherwise."""

    def __init__(self, base: str, store: FakeShopify):
        self.base, self.store = base, store
        self.host = base.removeprefix("http://")

    def stock(self, *sizes: str, pid: int = 1) -> None:
        """Only these sizes are in stock now."""
        for v in self.store.product(pid)["variants"]:
            v["available"] = v["title"] in sizes

    def checked(self, n: int = 2) -> None:
        """Wait until every running task has surely compared the store as it is now."""
        seen = len(self.store.feed_requests())
        wait_for(lambda: len(self.store.feed_requests()) >= seen + 2 * n)


@pytest.fixture
def shop():
    store = FakeShopify([make_product(1, "Dunk Low", available=False), make_product(2, "Other")])
    with serve(store.handle) as base:
        yield Shop(base, store)


@pytest.fixture
def valor():
    with fake_valor() as fake:
        yield fake


@pytest.fixture(autouse=True)
def fast_checks(monkeypatch):
    monkeypatch.setattr(ShopifyMonitor, "min_delay_ms", 10)


def add_task(eng, shop, item: str = SIZE_9, *, start: bool = True, **config) -> str:
    cfg = {"url": shop.base, "page_delay_ms": 0, "auto_buy": True, "auto_buy_item": item, **config}
    return eng.create_tasks({"type": "shopify", "config": cfg, "delay_ms": 20, "start": start})[0]["id"]


def ready(eng, valor, *, webhook: str = "") -> None:
    eng.update_settings({"valor_url": valor.url, "http_client": "urllib", "webhook_url": webhook})


def seeded(eng, tid: str) -> None:
    wait_for(lambda: eng.get_task(tid)["checks"] >= 1)


def locks(eng) -> list[dict]:
    return eng.auto_buyer.status()["locks"]


def bought(eng) -> list[dict]:
    return [a for a in eng.list_alerts() if a["kind"] == "auto_buy"]


def kinds(eng) -> list[str]:
    return [a["kind"] for a in reversed(eng.list_alerts())]


def buys(cap) -> list[tuple[str, str]]:
    return [(item.host, item.variant_id) for item in cap.buys]


# --- the item to buy, in the form -------------------------------------------------------------
@pytest.mark.parametrize("typed, saved", [
    ("4001", "4001"),
    (" 4001 ", "4001"),
    ("https://kith.com/cart/4001:1", "https://kith.com/cart/4001:1"),
    ("kith.com/cart/4001:1?discount=x", "https://kith.com/cart/4001:1"),
    ("https://www.kith.com/products/dunk?variant=4001&utm=x", "https://www.kith.com/products/dunk?variant=4001"),
    ("https://kith.com/en-gb/collections/new/products/dunk?variant=4001#a",
     "https://kith.com/products/dunk?variant=4001"),
])
def test_the_item_can_be_an_id_a_cart_link_or_a_product_link_with_a_variant(typed, saved):
    cfg = ShopifyMonitor.validate({"url": "kith.com", "auto_buy": True, "auto_buy_item": typed})
    assert cfg["auto_buy"] is True and cfg["auto_buy_item"] == saved
    assert ShopifyMonitor.validate(cfg) == cfg


@pytest.mark.parametrize("typed, message", [
    ("", "paste"),
    ("dunk low", "variant"),
    ("https://other.com/cart/4001:1", "other.com"),
    ("https://kith.com.evil.com/products/x?variant=4001", "kith.com.evil.com"),
    ("https://kith.com/cart/4001:2", "one"),
    ("https://kith.com/cart/4001:1,4002:1", "one"),
    ("https://kith.com/cart/4001", "variant"),
    ("https://kith.com/products/dunk?variant=abc", "variant"),
    ("https://kith.com/products/dunk?variant=1&variant=2", "variant"),
    ("https://kith.com/products/dunk", "size"),
    ("https://kith.com/collections/new", "variant"),
    ("４００１", "variant"),
])
def test_an_item_that_is_not_one_exact_variant_of_this_store_is_refused(typed, message):
    with pytest.raises(ValueError, match="Item to buy") as err:
        ShopifyMonitor.validate({"url": "kith.com", "auto_buy": True, "auto_buy_item": typed})
    assert message in str(err.value)


def test_auto_buy_is_off_by_default_and_takes_only_true_or_false():
    cfg = ShopifyMonitor.validate({"url": "kith.com"})
    assert cfg["auto_buy"] is False and cfg["auto_buy_item"] == ""
    assert ShopifyMonitor.validate({"url": "kith.com", "auto_buy_item": "left over"})["auto_buy_item"] == "left over"
    for value in ("false", "true", 2, [1]):
        with pytest.raises(ValueError, match="Auto-buy once"):
            ShopifyMonitor.validate({"url": "kith.com", "auto_buy": value, "auto_buy_item": "4001"})


def test_a_plain_product_link_is_looked_up_and_needs_a_single_size(eng, shop, valor):
    ready(eng, valor)
    shop.store.products.append(make_product(7, "Tote bag", sizes=("Default Title",)))
    tid = add_task(eng, shop, f"{shop.base}/products/air-test-7", start=False)
    assert eng.get_task(tid)["config"]["auto_buy_item"] == f"https://{shop.host}/products/air-test-7?variant=700"
    with pytest.raises(ApiError, match="Item to buy.*3 sizes") as err:
        add_task(eng, shop, f"{shop.base}/products/air-test-1", start=False)
    assert "9 = 101" in str(err.value)  # which ids to choose from
    with pytest.raises(ApiError, match="Item to buy"):
        add_task(eng, shop, f"{shop.base}/products/gone", start=False)
    with pytest.raises(ApiError, match="Item to buy"):
        eng.update_task(tid, {"config": {**eng.get_task(tid)["config"],
                                         "auto_buy_item": f"{shop.base}/products/air-test-1"}})
    assert len(eng.list_tasks()) == 1


# --- when it triggers (monitor alone) -----------------------------------------------------------
@pytest.mark.parametrize("mode", [{}, {"first_page_only": True}, {"full_scan_every": 5}])
def test_only_the_chosen_size_coming_in_stock_triggers(shop, mode):
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9, **mode)
    monitor.check()
    shop.stock("8", "10")
    monitor.check()
    assert cap.kinds() == ["restock"] and cap.buys == []
    shop.stock("8", "9", "10")
    monitor.check()
    assert buys(cap) == [(shop.host, SIZE_9)]
    item = cap.buys[0]
    assert (item.title, item.size, item.price) == ("Dunk Low", "9", "$150.00")
    monitor.check()
    assert len(cap.buys) == 1


@pytest.mark.parametrize("mode", [{}, {"first_page_only": True}, {"new_only": True}])
def test_a_new_product_with_the_chosen_size_in_stock_triggers(shop, mode):
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item="501", **mode)
    monitor.check()
    shop.store.products.insert(0, make_product(5, "Drop", available=[True, False, True]))
    monitor.check()
    assert cap.kinds() == ["new"] and cap.buys == []  # listed, but that size is sold out
    shop.store.products[0] = make_product(6, "Drop 2")
    monitor, cap = start(shop.base, monitor.state, auto_buy=True, auto_buy_item="601", **mode)
    monitor.check()
    assert buys(cap) == [(shop.host, "601")]


def test_a_new_size_triggers_when_it_is_in_stock(shop):
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item="199")
    monitor.check()
    variants = shop.store.product(1)["variants"]
    variants.append({**variants[0], "id": 198, "title": "11", "available": True})
    variants.append({**variants[0], "id": 199, "title": "12", "available": False})
    monitor.check()
    assert cap.kinds() == ["new_variant"] and cap.buys == []
    variants[-1]["available"] = True
    monitor.check()
    assert buys(cap) == [(shop.host, "199")]


def test_price_and_sold_out_alerts_never_trigger(shop):
    shop.stock("9")
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9, alert_price=True, alert_soldout=True)
    monitor.check()
    shop.store.product(1)["variants"][1]["price"] = "99.00"
    monitor.check()
    shop.stock()
    monitor.check()
    assert cap.kinds() == ["price", "sold_out"] and cap.buys == []


def test_the_first_check_never_triggers_and_says_why(shop):
    shop.stock("9")
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9)
    monitor.check()
    assert cap.buys == [] and any("already in stock" in msg for _, msg in cap.logs)


@pytest.mark.parametrize("config, words", [
    ({"auto_buy_item": SIZE_9}, "is sold out now"),
    ({"auto_buy_item": "999999"}, "isn't in the store's product list"),
    ({"auto_buy_item": SIZE_9, "keywords": "jordan"}, "doesn't match this task's keywords"),
])
def test_the_first_check_says_what_auto_buy_is_waiting_for(shop, config, words):
    monitor, cap = start(shop.base, auto_buy=True, **config)
    monitor.check()
    assert any(words in msg for _, msg in cap.logs)


def test_the_store_open_alert_itself_never_triggers(shop):
    shop.stock("9")
    shop.store.mode = "password"
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9)
    monitor.check()
    shop.store.mode = "ok"
    monitor.check()  # opens with the item in stock: the store is recorded for the first time now
    assert cap.kinds() == ["available"] and cap.buys == []


def test_a_drop_behind_the_password_page_triggers_with_its_new_product_alert(shop):
    """With + keywords, what matches when the store opens is alerted as new: a real detection."""
    shop.stock("9")
    shop.store.mode = "password"
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9, keywords="dunk")
    monitor.check()
    shop.store.mode = "ok"
    monitor.check()
    assert cap.kinds() == ["available", "new"] and buys(cap) == [(shop.host, SIZE_9)]


@pytest.mark.parametrize("config", [{"alert_restock": False}, {"new_only": True}, {"keywords": "jordan"}])
def test_a_restock_the_task_does_not_alert_on_does_not_trigger(shop, config):
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9, **config)
    monitor.check()
    shop.stock("9")
    monitor.check()
    assert cap.alerts == [] and cap.buys == []


def test_the_alert_limit_does_not_swallow_the_purchase(shop):
    shop.store.products[1:] = []
    shop.store.products.insert(0, make_product(3, available=False))
    monitor, cap = start(shop.base, auto_buy=True, auto_buy_item=SIZE_9, max_alerts=1)
    monitor.check()
    shop.stock("8", pid=3)
    shop.stock("9")
    monitor.check()
    assert len(cap.alerts) == 1 and buys(cap) == [(shop.host, SIZE_9)]


def test_a_task_with_the_option_off_never_triggers(shop):
    monitor, cap = start(shop.base, auto_buy=False, auto_buy_item=SIZE_9)
    monitor.check()
    shop.stock("9")
    monitor.check()
    assert cap.kinds() == ["restock"] and cap.buys == []


# --- the whole path ------------------------------------------------------------------------------
def test_one_quick_task_for_the_first_restock_and_none_after(eng, shop, valor, fake_discord):
    ready(eng, valor, webhook=f"{fake_discord.base}/hook")
    tid = add_task(eng, shop)
    seeded(eng, tid)
    for _ in range(3):
        shop.stock("9")
        shop.checked()
        shop.stock()
        shop.checked()
    wait_for(lambda: kinds(eng).count("restock") == 3 and len(bought(eng)) == 1)
    assert valor.requests == [f"GET /quickTask?url=https://{shop.host}/cart/101:1 HTTP/1.1"]
    assert [(e["key"], e["outcome"]) for e in locks(eng)] == [(f"{shop.host}/101", "accepted")]
    wait_for(lambda: len(fake_discord.posts) == 4)  # three restocks and what became of the purchase
    embed = next(p["embeds"][0] for _, p in fake_discord.posts if "Valor" in p["embeds"][0]["title"])
    assert embed["title"] == "Quick task sent to Valor: Dunk Low – 9"
    assert "doesn't mean it's bought" in embed["description"]
    assert any("already used" in msg for msg in task_logs(eng, tid))


def test_another_size_buys_nothing(eng, shop, valor):
    ready(eng, valor)
    seeded(eng, add_task(eng, shop))
    shop.stock("8", "10")
    wait_for(lambda: "restock" in kinds(eng))
    shop.checked()
    assert valor.requests == [] and locks(eng) == []


def test_already_in_stock_on_the_first_check_buys_nothing(eng, shop, valor):
    ready(eng, valor)
    shop.stock("9")
    tid = add_task(eng, shop)
    seeded(eng, tid)
    shop.checked()
    assert valor.requests == [] and locks(eng) == []
    assert any("already in stock" in msg for msg in task_logs(eng, tid))


def test_two_tasks_racing_for_one_item_send_one_quick_task(eng, shop, valor):
    ready(eng, valor)
    tids = [add_task(eng, shop) for _ in range(4)]
    for tid in tids:
        seeded(eng, tid)
    shop.stock("9")
    wait_for(lambda: kinds(eng).count("restock") == 4)
    shop.checked(4)
    assert len(valor.requests) == 1 and len(bought(eng)) == 1


def restock(shop, eng) -> None:
    """Sold out, then in stock again, both seen by the task."""
    shop.stock()
    shop.checked()
    before = kinds(eng).count("restock")
    shop.stock("9")
    wait_for(lambda: kinds(eng).count("restock") > before)
    time.sleep(0.1)


def test_the_lock_outlives_reset_edit_delete_and_a_restart(make_engine, shop, valor):
    eng = make_engine()
    ready(eng, valor)
    tid = add_task(eng, shop)
    seeded(eng, tid)
    restock(shop, eng)
    wait_for(lambda: len(bought(eng)) == 1)

    eng.reset_state(tid)
    shop.checked()
    restock(shop, eng)
    eng.update_task(tid, {"config": {**eng.get_task(tid)["config"], "max_alerts": 7}})
    shop.checked()
    restock(shop, eng)
    eng.delete_tasks([tid])
    tid = add_task(eng, shop)
    seeded(eng, tid)
    restock(shop, eng)
    eng.shutdown()
    again = make_engine()
    again.start()
    restock(shop, again)
    assert len(valor.requests) == 1 and len(locks(again)) == 1


def test_a_manual_reset_buys_only_on_the_next_restock(eng, shop, valor):
    ready(eng, valor)
    seeded(eng, add_task(eng, shop))
    restock(shop, eng)
    wait_for(lambda: len(bought(eng)) == 1)
    lock = locks(eng)[0]
    eng.reset_auto_buy({"key": lock["key"], "ts": lock["ts"]})  # while it is in stock
    shop.checked()
    time.sleep(0.1)
    assert len(valor.requests) == 1 and locks(eng) == []
    restock(shop, eng)
    wait_for(lambda: len(bought(eng)) == 2)
    restock(shop, eng)
    assert len(valor.requests) == 2


@pytest.mark.parametrize("mode, title, words", [
    ("500", "Valor refused the quick task", "HTTP 500"),
    ("redirect", "Valor refused the quick task", "HTTP 302"),
    ("drop", "No clear answer from Valor", "Check Valor before you reset this"),
    ("hang", "No clear answer from Valor", "Check Valor before you reset this"),
])
def test_a_bad_answer_is_one_attempt_and_is_told(eng, shop, monkeypatch, mode, title, words):
    monkeypatch.setattr(autobuy, "TOTAL_TIMEOUT_S", 0.3)
    with fake_valor(mode) as fake:
        ready(eng, fake)
        seeded(eng, add_task(eng, shop))
        restock(shop, eng)
        alert = wait_for(lambda: bought(eng))[0]
        assert alert["title"].startswith(title) and words in alert["description"]
        restock(shop, eng)
        assert len(fake.requests) == 1 and fake.connections == 1


def test_valor_closed_is_told_and_not_tried_again(eng, shop, valor):
    ready(eng, valor)
    eng.update_settings({"valor_url": f"http://127.0.0.1:{closed_port()}"})
    seeded(eng, add_task(eng, shop))
    restock(shop, eng)
    alert = wait_for(lambda: bought(eng))[0]
    assert alert["title"] == "Couldn't reach Valor: Dunk Low – 9" and "Nothing was sent" in alert["description"]
    ready(eng, valor)
    restock(shop, eng)
    assert valor.requests == []


def test_a_slow_valor_holds_up_neither_the_stock_alert_nor_the_checks(eng, shop, fake_discord):
    with fake_valor("hang") as fake:
        ready(eng, fake, webhook=f"{fake_discord.base}/hook")
        seeded(eng, add_task(eng, shop))
        shop.stock("9")
        wait_for(lambda: fake.requests)
        wait_for(lambda: [p for _, p in fake_discord.posts if "Restock" in p["embeds"][0]["author"]["name"]])
        shop.checked(3)
        assert bought(eng) == [] and locks(eng)[0]["outcome"] == "sending"


def test_nothing_is_bought_when_the_lock_cannot_be_saved(eng, shop, valor, monkeypatch):
    ready(eng, valor)
    seeded(eng, add_task(eng, shop))

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(autobuy, "write_json", full)
    restock(shop, eng)
    alert = wait_for(lambda: bought(eng))[0]
    assert alert["title"].startswith("Auto-buy didn't send anything") and "No space left" in alert["description"]
    assert valor.requests == []


def test_nothing_is_bought_while_the_lock_file_is_corrupt(make_engine, data_dir, shop, valor):
    data_dir.mkdir(exist_ok=True)
    (data_dir / "autobuy.json").write_text('{"version": 1, "loc')
    eng = make_engine()
    eng.start()
    assert any("autobuy.json" in msg for msg in task_logs(eng, level="error"))
    ready(eng, valor)
    seeded(eng, add_task(eng, shop))
    restock(shop, eng)
    assert "autobuy.json" in wait_for(lambda: bought(eng))[0]["description"]
    assert valor.requests == []


def test_a_quick_task_cut_off_by_a_crash_is_unknown_and_never_sent_again(make_engine, data_dir, shop, valor):
    eng = make_engine()
    ready(eng, valor)
    seeded(eng, add_task(eng, shop))
    restock(shop, eng)
    wait_for(lambda: len(bought(eng)) == 1)
    eng.shutdown()
    path = data_dir / "autobuy.json"
    data = json.loads(path.read_text("utf-8"))
    data["locks"][f"{shop.host}/101"]["outcome"] = "sending"
    path.write_text(json.dumps(data), "utf-8")
    again = make_engine()
    again.start()
    assert bought(again)[0]["title"].startswith("No clear answer from Valor")
    restock(shop, again)
    assert len(valor.requests) == 1 and locks(again)[0]["outcome"] == "unknown"


def test_the_tasks_proxies_are_not_used_for_valor(eng, shop, valor):
    """The fake store is this task's proxy: it answers for http://shop.example.com."""
    ready(eng, valor)
    proxy = serve.last
    plist = eng.save_proxy_list({"name": "p", "proxies": shop.host})
    task = eng.create_tasks({"type": "shopify", "delay_ms": 20, "start": True, "proxy_list_id": plist["id"], "config": {
        "url": "http://shop.example.com", "page_delay_ms": 0, "auto_buy": True, "auto_buy_item": SIZE_9}})[0]
    seeded(eng, task["id"])
    restock(shop, eng)
    wait_for(lambda: bought(eng))
    paths = [path for _, path, _ in proxy.hits]
    assert any(p.startswith("http://shop.example.com/products.json") for p in paths)  # the store: through the proxy
    assert not any("quickTask" in p for p in paths)
    assert valor.requests == ["GET /quickTask?url=https://shop.example.com/cart/101:1 HTTP/1.1"]


def test_no_valor_address_means_off(eng, shop):
    eng.update_settings({"http_client": "urllib"})
    tid = add_task(eng, shop)
    seeded(eng, tid)
    restock(shop, eng)
    wait_for(lambda: any("auto-buy is off" in msg for msg in task_logs(eng, tid)))
    assert locks(eng) == [] and bought(eng) == []


# --- detections that must not count any more ------------------------------------------------------
def slow_restock(eng, shop, valor, monkeypatch, meanwhile) -> None:
    """The task finds the restock, and ``meanwhile`` happens before it reports it."""
    ready(eng, valor)
    tid = add_task(eng, shop)
    seeded(eng, tid)
    runner = eng.runners[tid]
    real = eng._on_auto_buy
    done = []

    def late(r, item):
        if r is runner:
            meanwhile(tid)
            done.append(real(r, item))

    monkeypatch.setattr(eng, "_on_auto_buy", late)
    shop.stock("9")
    wait_for(lambda: done)
    time.sleep(0.15)


@pytest.mark.parametrize("meanwhile", [
    lambda eng, tid: eng.stop_task(tid),
    lambda eng, tid: eng.reset_state(tid),
    lambda eng, tid: eng.delete_tasks([tid]),
    lambda eng, tid: eng.update_task(tid, {"config": {**eng.get_task(tid)["config"], "auto_buy": False}}),
    lambda eng, tid: setattr(eng, "_closing", True),
], ids=["stopped", "reset", "deleted", "edited", "quitting"])
def test_a_stale_detection_buys_nothing(eng, shop, valor, monkeypatch, meanwhile):
    slow_restock(eng, shop, valor, monkeypatch, lambda tid: meanwhile(eng, tid))
    assert valor.requests == [] and locks(eng) == []


def test_a_task_that_is_only_being_renamed_still_buys(eng, shop, valor, monkeypatch):
    """As with alerts: its state is kept, so its successor won't see this restock again."""
    slow_restock(eng, shop, valor, monkeypatch, lambda tid: eng.update_task(tid, {"name": "New name"}))
    assert len(valor.requests) == 1
