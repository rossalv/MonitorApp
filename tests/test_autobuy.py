"""Auto-buy once, the parts: the Valor address, the one request, and the lock that allows
only one. Valor is always a fake on 127.0.0.1 that counts what it gets. The whole path
from a restock to one quick task is in test_autobuy_tasks.py."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from monitorapp import autobuy
from monitorapp.autobuy import AutoBuyer, normalize_valor_url, quick_task_path, send_quick_task
from monitorapp.monitors import BuyItem
from tests.fake_valor import fake_valor
from tests.test_core import closed_port, wait_for

ITEM = BuyItem(host="shop.example.com", variant_id="4001", title="Dunk Low", size="9",
               url="https://shop.example.com/products/dunk-low")
KEY = "shop.example.com/4001"


@pytest.fixture
def valor():
    with fake_valor() as fake:
        yield fake


@pytest.fixture
def quick_timeouts(monkeypatch):
    monkeypatch.setattr(autobuy, "TOTAL_TIMEOUT_S", 0.4)


@pytest.fixture
def disk_full(monkeypatch):
    """Call it to make every later save of the lock file fail."""
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    return lambda: monkeypatch.setattr(autobuy, "write_json", full)


class Buyer:
    """An AutoBuyer on a folder, with what it logged and announced."""

    def __init__(self, folder, valor_url: str):
        self.logs: list[tuple[str, str]] = []
        self.told: list[dict] = []
        self.address = valor_url
        self.auto = AutoBuyer(folder / "autobuy.json", get_address=lambda: self.address,
                              log=lambda level, msg, ctx: self.logs.append((level, msg)),
                              announce=lambda entry, ctx: self.told.append(entry))

    def buy(self, item: BuyItem = ITEM, wanted=lambda: True) -> None:
        self.auto.trigger(item, still_wanted=wanted).join(5)

    @property
    def locks(self) -> list[dict]:
        return self.auto.status()["locks"]

    def outcomes(self) -> list[str]:
        return [e["outcome"] for e in self.locks]

    def told_outcomes(self) -> list[str]:
        return [e["outcome"] for e in self.told]


def on_disk(folder) -> dict:
    return json.loads((folder / "autobuy.json").read_text("utf-8"))["locks"]


# --- the Valor address ---------------------------------------------------------------------
@pytest.mark.parametrize("typed, expected", [
    ("", ""),
    ("  ", ""),
    ("http://192.168.1.50:5000", "http://192.168.1.50:5000"),
    (" HTTP://My-PC:5000/ ", "http://my-pc:5000"),
    ("my-pc:5000", "http://my-pc:5000"),
    ("http://my-pc:5000/quickTask?url=https://kith.com/cart/1:1", "http://my-pc:5000"),
])
def test_the_valor_address_is_reduced_to_its_origin(typed, expected):
    assert normalize_valor_url(typed) == expected


@pytest.mark.parametrize("typed", [
    "http://my-pc", "https://my-pc:5000", "http://user:pw@my-pc:5000", "ftp://a:1", "http://my-pc:5000/other",
    "http://my pc:5000", "http://my-pc:99999", "http://my-pc:0", "http://a\r\nb:5000", "nonsense",
    "http://[::1]:5000", 5000])
def test_a_bad_valor_address_is_refused(typed):
    with pytest.raises(ValueError, match="Valor address"):
        normalize_valor_url(typed)


# --- the request ----------------------------------------------------------------------------
def test_the_request_is_exactly_the_working_link_with_nothing_encoded(valor):
    result = send_quick_task(valor.url, "shop.example.com", "4001")
    assert (result.outcome, result.reply) == ("accepted", "started")
    assert valor.requests == ["GET /quickTask?url=https://shop.example.com/cart/4001:1 HTTP/1.1"]


@pytest.mark.parametrize("host, variant", [
    ("shop.example.com", "4001:2"), ("shop.example.com", "4001,5"), ("shop.example.com", ""),
    ("shop.example.com", "４００１"), ("shop.example.com", "4001\n"), ("shop.example.com/x", "4001"),
    ("shop.example.com\n", "4001"), ("shop example.com", "4001"), ("a@b.com", "4001"), ("", "4001"),
    ("shop.example.com?x", "4001"), ("shop.example.com&url=y", "4001"),
])
def test_only_a_plain_host_and_digits_ever_reach_the_link(host, variant):
    with pytest.raises(ValueError):
        quick_task_path(host, variant)


@pytest.mark.parametrize("mode, outcome", [
    ("ok", "accepted"), ("500", "refused"), ("redirect", "refused"), ("hang", "unknown"), ("drop", "unknown"),
    ("trickle", "unknown"), ("garbage", "unknown")])
def test_every_outcome_is_one_attempt(quick_timeouts, mode, outcome):
    with fake_valor(mode) as fake:
        started = time.monotonic()
        result = send_quick_task(fake.url, "shop.example.com", "4001")
        assert result.outcome == outcome and result.detail
        assert time.monotonic() - started < 3
        time.sleep(0.1)  # a retry or a followed redirect would show up now
        assert (len(fake.requests), fake.connections) == (1, 1)


def test_valor_closed_is_not_reachable():
    result = send_quick_task(f"http://127.0.0.1:{closed_port()}", "shop.example.com", "4001")
    assert result.outcome == "unreachable" and result.detail


def test_environment_proxies_are_not_used(valor, monkeypatch):
    with fake_valor() as proxy:
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.url)
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        assert send_quick_task(valor.url, "shop.example.com", "4001").outcome == "accepted"
        assert (len(valor.requests), proxy.connections) == (1, 0)


# --- the lock --------------------------------------------------------------------------------
def test_an_item_is_sent_once_and_stays_locked_after_a_restart(tmp_path, valor):
    first = Buyer(tmp_path, valor.url)
    first.buy()
    first.buy()
    assert len(valor.requests) == 1 and first.told_outcomes() == ["accepted"]
    again = Buyer(tmp_path, valor.url)
    again.auto.recover()
    again.buy()
    assert len(valor.requests) == 1 and again.told == []
    lock = again.locks[0]
    assert (lock["key"], lock["outcome"], lock["title"], lock["size"]) == (KEY, "accepted", "Dunk Low", "9")


def test_www_does_not_make_it_another_item_but_another_size_is(tmp_path, valor):
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy()
    buyer.buy(BuyItem(host="www.shop.example.com", variant_id="4001"))
    assert len(valor.requests) == 1
    buyer.buy(BuyItem(host="shop.example.com", variant_id="4002"))
    assert len(valor.requests) == 2


def test_the_lock_is_on_disk_before_valor_is_asked(tmp_path, monkeypatch):
    seen = []

    def send(address, host, variant_id):
        seen.append(on_disk(tmp_path)[KEY]["outcome"])
        return autobuy.Result("accepted", "HTTP 200")

    monkeypatch.setattr(autobuy, "send_quick_task", send)
    Buyer(tmp_path, "http://127.0.0.1:1").buy()
    assert seen == ["sending"] and on_disk(tmp_path)[KEY]["outcome"] == "accepted"


def test_racing_triggers_send_one_request(tmp_path, valor):
    buyer = Buyer(tmp_path, valor.url)
    threads = [buyer.auto.trigger(ITEM, still_wanted=lambda: True) for _ in range(20)]
    for t in threads:
        t.join(5)
    assert len(valor.requests) == 1


@pytest.mark.parametrize("mode, outcome", [("500", "refused"), ("redirect", "refused"), ("hang", "unknown"),
                                           ("drop", "unknown")])
def test_a_failed_attempt_keeps_the_lock(tmp_path, quick_timeouts, mode, outcome):
    with fake_valor(mode) as fake:
        buyer = Buyer(tmp_path, fake.url)
        buyer.buy()
        buyer.buy()
        assert len(fake.requests) == 1
        assert buyer.outcomes() == [outcome] == buyer.told_outcomes()


def test_valor_closed_keeps_the_lock_too(tmp_path, valor):
    buyer = Buyer(tmp_path, f"http://127.0.0.1:{closed_port()}")
    buyer.buy()
    buyer.address = valor.url  # Valor is opened afterwards
    buyer.buy()
    assert valor.requests == [] and buyer.outcomes() == ["unreachable"]


def test_a_bug_while_sending_keeps_the_lock_as_unknown(tmp_path, monkeypatch):
    def broken(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(autobuy, "send_quick_task", broken)
    buyer = Buyer(tmp_path, "http://127.0.0.1:1")
    buyer.buy()
    assert buyer.outcomes() == ["unknown"] == buyer.told_outcomes()


def test_nothing_is_sent_when_the_lock_cannot_be_saved(tmp_path, valor, disk_full):
    buyer = Buyer(tmp_path, valor.url)
    disk_full()
    buyer.buy()
    assert valor.requests == [] and buyer.locks == []
    assert buyer.told_outcomes() == ["not_sent"] and "No space left" in buyer.told[0]["detail"]


@pytest.mark.parametrize("content", [
    "", "{", "[]", "{}", '{"version": 1}', '{"version": 1, "locks": []}', '{"version": 2, "locks": {}}',
    '{"version": 1, "locks": {"a/1": 5}}', '{"version": 1, "locks": {"a/1": {"outcome": "whatever", "ts": 1}}}'])
def test_nothing_is_sent_while_the_lock_file_is_corrupt_and_the_file_is_left_alone(tmp_path, valor, content):
    path = tmp_path / "autobuy.json"
    path.write_text(content)
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy()
    assert valor.requests == [] and buyer.told_outcomes() == ["not_sent"]
    assert "autobuy.json" in buyer.auto.status()["error"] and path.read_text() == content
    path.unlink()  # what the message asks for; no restart needed
    buyer.buy()
    assert len(valor.requests) == 1 and buyer.auto.status()["error"] == ""


def test_nothing_is_sent_while_the_lock_file_cannot_be_opened(tmp_path, valor):
    (tmp_path / "autobuy.json").mkdir()  # opening it fails, whoever runs the tests
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy()
    assert valor.requests == [] and buyer.told_outcomes() == ["not_sent"]


def test_a_crash_before_the_answer_shows_as_unknown_and_is_never_sent_again(tmp_path, valor):
    Buyer(tmp_path, valor.url).buy()
    data = json.loads((tmp_path / "autobuy.json").read_text())
    data["locks"][KEY]["outcome"] = "sending"  # as it is on disk while Valor is being asked
    (tmp_path / "autobuy.json").write_text(json.dumps(data))
    again = Buyer(tmp_path, valor.url)
    again.auto.recover()
    again.buy()
    assert len(valor.requests) == 1
    assert again.outcomes() == ["unknown"] == again.told_outcomes()
    third = Buyer(tmp_path, valor.url)
    third.auto.recover()
    assert third.told == []  # said once


def test_a_process_killed_while_valor_is_asked_never_asks_again(tmp_path):
    code = ("import sys; from pathlib import Path; from monitorapp.autobuy import AutoBuyer; "
            "from monitorapp.monitors import BuyItem; "
            "AutoBuyer(Path(sys.argv[1]), get_address=lambda: sys.argv[2], log=print, announce=print)"
            ".trigger(BuyItem('shop.example.com', '4001'), still_wanted=lambda: True).join()")
    with fake_valor("hang") as fake:
        app = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "autobuy.json"), fake.url],
                               cwd=Path(__file__).resolve().parent.parent)
        wait_for(lambda: fake.requests, timeout=15)
        app.kill()
        app.wait(10)
        again = Buyer(tmp_path, fake.url)
        again.auto.recover()
        again.buy()
        assert len(fake.requests) == 1 and again.told_outcomes() == ["unknown"] == again.outcomes()


def test_without_an_address_nothing_is_sent_or_locked(tmp_path):
    buyer = Buyer(tmp_path, "")
    buyer.buy()
    assert buyer.locks == [] and buyer.told == [] and "Valor address" in buyer.logs[-1][1]


def test_a_detection_nobody_wants_any_more_is_not_sent(tmp_path, valor):
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy(wanted=lambda: False)
    assert valor.requests == [] and buyer.locks == []
    answers = iter([True, False])  # stopped while the lock was being written
    buyer.buy(wanted=lambda: next(answers))
    assert valor.requests == [] and buyer.locks == [] and on_disk(tmp_path) == {}


def test_nothing_is_sent_once_closed(tmp_path, valor):
    buyer = Buyer(tmp_path, valor.url)
    buyer.auto.close(0)
    buyer.buy()
    assert valor.requests == [] and buyer.locks == []


def test_quitting_during_a_request_leaves_it_unknown(tmp_path):
    with fake_valor("hang") as fake:
        buyer = Buyer(tmp_path, fake.url)
        thread = buyer.auto.trigger(ITEM, still_wanted=lambda: True)
        wait_for(lambda: fake.requests)
        buyer.auto.close(0.05)
        fake.release.set()
        thread.join(5)
        again = Buyer(tmp_path, fake.url)
        again.auto.recover()
        assert again.told_outcomes() == ["unknown"] and len(fake.requests) == 1


# --- reset ----------------------------------------------------------------------------------
def test_a_reset_sends_nothing_itself_and_allows_one_more(tmp_path, valor):
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy()
    buyer.auto.reset(KEY, buyer.locks[0]["ts"])
    assert buyer.locks == [] and len(valor.requests) == 1
    again = Buyer(tmp_path, valor.url)
    again.buy()
    again.buy()
    assert len(valor.requests) == 2


def test_a_reset_only_lifts_the_lock_the_user_saw(tmp_path, valor):
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy()
    for key, ts in ((KEY, buyer.locks[0]["ts"] - 1), ("shop.example.com/9999", 1), (None, None)):
        with pytest.raises(LookupError):
            buyer.auto.reset(key, ts)
    assert len(buyer.locks) == 1


def test_a_reset_that_cannot_be_saved_keeps_the_lock(tmp_path, valor, disk_full):
    buyer = Buyer(tmp_path, valor.url)
    buyer.buy()
    disk_full()
    with pytest.raises(OSError):
        buyer.auto.reset(KEY, buyer.locks[0]["ts"])
    buyer.buy()
    assert len(valor.requests) == 1 and len(buyer.locks) == 1


def test_a_request_in_flight_cannot_be_reset(tmp_path):
    with fake_valor("hang") as fake:
        buyer = Buyer(tmp_path, fake.url)
        thread = buyer.auto.trigger(ITEM, still_wanted=lambda: True)
        wait_for(lambda: fake.requests)
        lock = buyer.locks[0]
        assert lock["outcome"] == "sending"
        with pytest.raises(LookupError):
            buyer.auto.reset(lock["key"], lock["ts"])
        fake.release.set()
        thread.join(5)
