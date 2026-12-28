"""Auto-buy once over the API: the settings, the lock list and reset, on the PC and from a
paired phone."""

from __future__ import annotations

import pytest

from monitorapp.monitors import BuyItem
from monitorapp.storage import Storage
from tests.fake_valor import fake_valor
from tests.test_core import (closed_port, data_dir, dummy, eng, make_engine, task_logs, wait_for)  # noqa: F401
from tests.test_remote import FORBIDDEN, addresses, local_json, paired, pc  # noqa: F401

ITEM = BuyItem("shop.example.com", "4001", "Dunk Low", "9")
KEY = "shop.example.com/4001"


@pytest.fixture
def valor():
    with fake_valor() as fake:
        yield fake


def set_address(pc, url: str) -> tuple[int, dict]:
    return local_json(pc.local, "PUT", "/api/settings", {"valor_url": url})


def buy(pc) -> None:
    pc.eng.auto_buyer.trigger(ITEM, still_wanted=lambda: True).join(5)


def test_the_valor_address_is_a_setting_that_is_off_by_default(pc, data_dir):
    assert local_json(pc.local, "GET", "/api/settings")[1]["valor_url"] == ""
    status, settings = set_address(pc, "http://my-pc:5000/quickTask?url=https://a.com/cart/1:1")
    assert (status, settings["valor_url"]) == (200, "http://my-pc:5000")
    assert Storage(data_dir).load_settings()["valor_url"] == "http://my-pc:5000"
    status, data = set_address(pc, "my-pc")
    assert status == 400 and "Valor address" in data["error"]
    assert pc.eng.get_settings()["valor_url"] == "http://my-pc:5000"
    assert set_address(pc, "")[1]["valor_url"] == ""


def test_a_hand_edited_bad_address_counts_as_off(data_dir):
    storage = Storage(data_dir)
    storage.save("settings", {"valor_url": "ftp://x"})
    assert storage.load_settings()["valor_url"] == ""


def test_a_phone_cannot_change_the_valor_address(pc):
    set_address(pc, "http://my-pc:5000")
    phone = paired(pc)
    for value in ("http://other:5000", "", None, "junk", 7, ["http://my-pc:5000"]):
        assert phone.json("PUT", "/api/settings", {"valor_url": value, "theme": "dark"}) == (403, FORBIDDEN)
    settings = pc.eng.get_settings()
    assert (settings["valor_url"], settings["theme"]) == ("http://my-pc:5000", "system")
    # It sees the address, and may send the whole settings form back.
    status, settings = phone.json("PUT", "/api/settings", {"valor_url": "http://my-pc:5000", "theme": "dark"})
    assert status == 200 and (settings["valor_url"], settings["theme"]) == ("http://my-pc:5000", "dark")


def test_changing_the_address_does_not_restart_phone_access(pc):
    phone = paired(pc)
    before = pc.app.remote._server
    set_address(pc, "http://my-pc:5000")
    assert pc.app.remote._server is before and phone.json("GET", "/api/tasks")[0] == 200


def test_the_locks_are_listed_and_reset_on_the_pc(pc, valor):
    set_address(pc, valor.url)
    buy(pc)
    status, data = local_json(pc.local, "GET", "/api/auto-buy")
    assert status == 200 and data["error"] == ""
    lock = data["locks"][0]
    assert (lock["key"], lock["title"], lock["size"], lock["outcome"]) == (KEY, "Dunk Low", "9", "accepted")
    assert local_json(pc.local, "GET", "/api/bootstrap")[1]["auto_buy"] == data
    assert local_json(pc.local, "POST", "/api/auto-buy/reset", {"key": KEY, "ts": lock["ts"] - 5})[0] == 409
    assert local_json(pc.local, "POST", "/api/auto-buy/reset", {})[0] == 409
    assert local_json(pc.local, "POST", "/api/auto-buy/reset", [])[0] == 400
    assert local_json(pc.local, "POST", "/api/auto-buy/reset", {"key": KEY, "ts": lock["ts"]}) == \
        (200, {"locks": [], "error": ""})
    assert len(valor.requests) == 1


def test_a_phone_sees_and_resets_locks_and_that_is_logged_with_its_name(pc, valor):
    set_address(pc, valor.url)
    buy(pc)
    phone = paired(pc)
    lock = phone.json("GET", "/api/auto-buy")[1]["locks"][0]
    assert phone.json("GET", "/api/bootstrap")[1]["auto_buy"]["locks"] == [lock]
    assert phone.json("POST", "/api/auto-buy/reset", {"key": KEY, "ts": lock["ts"]})[0] == 200
    assert "Phone 'Pixel 7': allowed another auto-buy" in task_logs(pc.eng)
    assert pc.eng.auto_buyer.status()["locks"] == []


def test_a_phone_can_turn_auto_buy_on_and_off_for_a_task(pc):
    phone = paired(pc)
    status, views = phone.json("POST", "/api/tasks", {"type": "shopify", "config": {
        "url": "kith.com", "auto_buy": True, "auto_buy_item": "https://kith.com/products/x?variant=4001"}})
    assert status == 200 and views[0]["config"]["auto_buy"] is True
    config = {**views[0]["config"], "auto_buy": False}
    status, view = phone.json("PUT", f"/api/tasks/{views[0]['id']}", {"config": config})
    assert status == 200 and view["config"]["auto_buy"] is False
    config["auto_buy"] = "false"  # a string must not count as on
    assert phone.json("PUT", f"/api/tasks/{views[0]['id']}", {"config": config})[0] == 400


def test_every_change_of_the_locks_is_sent_to_the_open_pages(pc, valor):
    set_address(pc, valor.url)
    q = pc.eng.bus.subscribe()
    buy(pc)
    lock = pc.eng.auto_buyer.status()["locks"][0]
    pc.eng.reset_auto_buy({"key": KEY, "ts": lock["ts"]})
    seen = []
    while not q.empty():
        event, data = q.get_nowait()
        if event == "auto_buy":
            seen.append([e["outcome"] for e in data["locks"]])
    assert seen == [["sending"], ["accepted"], []]


def test_the_form_shows_the_item_only_with_the_switch_on():
    from monitorapp.monitors.shopify import ShopifyMonitor
    fields = {f["key"]: f for f in ShopifyMonitor.meta()["fields"]}
    assert fields["auto_buy"]["default"] is False
    assert fields["auto_buy_item"]["shown_by"] == "auto_buy"
    for words in ("1 profile and 1 checkout task", "low-limit card", "Valor must be open", "in its list"):
        assert words in fields["auto_buy"]["help"]
