"""The core: proxies, keyword filters, Discord delivery, the HTTP client, the task
engine and the local server. Everything runs against servers on 127.0.0.1."""

from __future__ import annotations

import gzip
import http.client
import importlib
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from monitorapp import APP_NAME, __version__
from monitorapp import app as app_mod
from monitorapp import discord
from monitorapp import engine as engine_mod
from monitorapp import http as http_mod
from monitorapp import util as util_mod
from monitorapp.discord import DiscordNotifier, build_payload, is_discord_webhook, mask_webhook
from monitorapp.engine import MAX_DELAY_MS, ApiError, Engine
from monitorapp.filters import KeywordFilter
from monitorapp.http import (HAVE_CURL_CFFI, HttpClient, HttpError, NetworkError, RateLimited, _decompress,
                             curl_cffi_install_command)
from monitorapp.monitors import Alert, BaseMonitor, Field, MonitorError, load_plugins, register
from monitorapp.monitors import base as monitors_base
from monitorapp.proxies import Proxy, ProxyRotator, parse_proxy, parse_proxy_list
from monitorapp.server import App, make_server
from monitorapp.storage import DEFAULT_SETTINGS, Storage
from tests.helpers import json_response, make_ctx, serve

BACKENDS = pytest.mark.parametrize("prefer", [
    "urllib",
    pytest.param("curl_cffi", marks=pytest.mark.skipif(not HAVE_CURL_CFFI, reason="curl_cffi is not installed")),
])


def wait_for(predicate, timeout: float = 5.0, interval: float = 0.01):
    """Poll until ``predicate()`` is truthy and return its value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {predicate}")
        time.sleep(interval)


def closed_port() -> int:
    """A local port with nothing listening on it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# =====================================================================================
# proxies
# =====================================================================================
@pytest.mark.parametrize("line, expected", [
    ("1.2.3.4:8080", Proxy("http", "1.2.3.4", 8080)),
    ("  proxy.example.com:3128  ", Proxy("http", "proxy.example.com", 3128)),
    ("proxy.example.com:3128:user:pass", Proxy("http", "proxy.example.com", 3128, "user", "pass")),
    ("host:8000:user-zone-us:pa:ss:word", Proxy("http", "host", 8000, "user-zone-us", "pa:ss:word")),
    ("user:pass@host:8000", Proxy("http", "host", 8000, "user", "pass")),
    ("user:p@ss:w@host:8000", Proxy("http", "host", 8000, "user", "p@ss:w")),
    ("http://host:8000", Proxy("http", "host", 8000)),
    ("HTTPS://Host.Example.com:443", Proxy("https", "host.example.com", 443)),
    ("http://user:pass@host:8000", Proxy("http", "host", 8000, "user", "pass")),
    ("http://user:pa:ss@host:8000", Proxy("http", "host", 8000, "user", "pa:ss")),
    ("http://us%40er:p%40ss%3Aw%2Frd@host:8000/", Proxy("http", "host", 8000, "us@er", "p@ss:w/rd")),
    ("socks5://host:1080", Proxy("socks5", "host", 1080)),
    ("socks5h://user:pass@host:1080", Proxy("socks5h", "host", 1080, "user", "pass")),
    ("socks4://host:1080", Proxy("socks4", "host", 1080)),
])
def test_parse_proxy_reads_every_documented_format(line, expected):
    proxy = parse_proxy(line)
    assert proxy == expected
    assert parse_proxy(proxy.url) == proxy  # .url round-trips, special characters included


def test_proxy_url_encodes_credentials():
    proxy = parse_proxy("us@er:p@ss:w/rd@host:8000")
    assert (proxy.username, proxy.password) == ("us@er", "p@ss:w/rd")
    assert proxy.url == "http://us%40er:p%40ss%3Aw%2Frd@host:8000"


@pytest.mark.parametrize("line, user, password", [
    ("proxy.example.com:8000:user:p@ssword", "user", "p@ssword"),
    ("proxy.example.com:8000:me@mail.com:secret", "me@mail.com", "secret"),
])
def test_host_port_user_pass_allows_an_at_sign_in_the_credentials(line, user, password):
    assert parse_proxy(line) == Proxy("http", "proxy.example.com", 8000, user, password)


@pytest.mark.parametrize("line, message", [
    ("", "empty"),
    ("host", "expected host:port"),
    ("host:8000:user", "expected host:port"),
    ("host:http", "bad port"),
    ("host:0", "bad port"),
    ("host:65536", "bad port"),
    (":8000", "missing host"),
    ("ftp://host:21", "unsupported proxy scheme 'ftp'"),
    ("http://host", "missing host or port"),
    ("http://host:99999", "out of range"),
    ("http://host:abc", "could not be cast"),
])
def test_parse_proxy_rejects_junk(line, message):
    with pytest.raises(ValueError, match=message):
        parse_proxy(line)


@pytest.mark.parametrize("line", ["http://[::1]:8080", "user:pass@[::1]:8080", "[::1]:8080", "[::1]:8080:user:pass"])
def test_parse_proxy_supports_ipv6_hosts(line):
    proxy = parse_proxy(line)
    assert (proxy.host, proxy.port) == ("::1", 8080)
    assert "[::1]:8080" in proxy.url and "[::1]:8080" in proxy.masked
    assert parse_proxy(proxy.url) == proxy


@pytest.mark.parametrize("line", ["host:8000:user:hunter2", "user:hunter2@host:8000",
                                  "http://user:hunter2@host:8000", "socks5://user:hunter2@host:1080"])
def test_masked_never_shows_the_password(line):
    proxy = parse_proxy(line)
    assert "hunter2" not in proxy.masked
    assert proxy.masked == "user:***@host:" + str(proxy.port)
    assert parse_proxy("host:8000").masked == "host:8000"


def test_parse_proxy_list_skips_comments_blanks_and_duplicates():
    text = "# residential, US\r\n1.1.1.1:80\r\n\r\n  2.2.2.2:81:u:p  \r\n1.1.1.1:80\r\n#2.2.2.2:82\r\n"
    assert parse_proxy_list(text) == (["1.1.1.1:80", "2.2.2.2:81:u:p"], [])
    assert parse_proxy_list(["1.1.1.1:80", " 1.1.1.1:80 ", ""]) == (["1.1.1.1:80"], [])
    assert parse_proxy_list(None) == ([], [])


def test_parse_proxy_list_reports_bad_lines_with_their_line_number():
    good, errors = parse_proxy_list("1.1.1.1:80\n\nnot-a-proxy\nhost:99999\n# fine\nftp://x:1")
    assert good == ["1.1.1.1:80"]
    assert errors == ["Line 3: expected host:port or host:port:user:pass (not-a-proxy)",
                      "Line 4: bad port '99999' (host:99999)",
                      "Line 6: unsupported proxy scheme 'ftp' (ftp://x:1)"]


LINES = ["10.0.0.1:80", "10.0.0.2:80", "10.0.0.3:80"]


def test_rotator_round_robins():
    rotator = ProxyRotator(LINES)
    seq = [rotator.next() for _ in range(7)]
    assert {p.host for p in seq[:3]} == {"10.0.0.1", "10.0.0.2", "10.0.0.3"}
    assert seq[3:6] == seq[:3] and seq[6] == seq[0]
    assert len(rotator) == 3 and rotator


def test_rotators_start_at_a_random_proxy():
    firsts = {ProxyRotator(LINES).next().host for _ in range(40)}
    assert len(firsts) > 1


def test_rotator_skips_benched_proxies_until_they_cool_down():
    rotator = ProxyRotator(LINES)
    bad = rotator.next()
    rotator.penalize(bad, 0.2)
    assert bad not in [rotator.next() for _ in range(6)]
    time.sleep(0.25)
    assert bad in [rotator.next() for _ in range(3)]


def test_rotator_uses_the_proxy_that_recovers_first_when_all_are_benched():
    rotator = ProxyRotator(LINES)
    a, b, c = rotator.proxies
    rotator.penalize(a, 50)
    rotator.penalize(b, 10)
    rotator.penalize(c, 30)
    assert [rotator.next() for _ in range(3)] == [b, b, b]


def test_rotator_is_sticky_when_not_rotating_every_request():
    rotator = ProxyRotator(LINES, rotate_every_request=False)
    first = rotator.next()
    assert [rotator.next() for _ in range(5)] == [first] * 5
    rotator.penalize(first, 30)
    second = rotator.next()
    assert second != first
    assert [rotator.next() for _ in range(5)] == [second] * 5


def test_rotator_without_proxies():
    rotator = ProxyRotator(["", "junk", "host:0"])
    assert len(rotator) == 0 and not rotator
    assert rotator.next() is None
    rotator.penalize(None)  # no-op


# =====================================================================================
# keyword filter
# =====================================================================================
@pytest.mark.parametrize("keywords, text, expected", [
    ("+dunk, +low, -kids", "Nike Dunk Low Panda", True),
    ("+dunk, +low, -kids", "Nike Dunk Low Kids", False),
    ("+dunk, +low, -kids", "Nike Dunk High", False),
    ("dunk, LOW", "nike dunk low", True),                   # no sign means +, case-insensitive
    ("jordan|dunk, -gs", "Air Jordan 1", True),
    ("jordan|dunk, -gs", "Nike Dunk Low", True),
    ("jordan|dunk, -gs", "Air Jordan 1 GS", False),
    ("jordan|dunk, -gs", "Air Max 90", False),
    ("air max 90", "Nike Air Max 90 Triple White", True),   # all words, any order
    ("air max 90", "Nike 90s Air Force Max", True),
    ("air max 90", "Nike Air Max 1", False),
    ("air max | dunk low, -kids", "Dunk Low", True),
    ("air max | dunk low, -kids", "Air Max Kids", False),
    ("-gs|ps|td", "Jordan 4 PS", False),
    ("+dunk\n-kids\n+low", "Dunk Low", True),               # newlines separate terms too
    ("+dunk\r\n-kids", "Dunk Low Kids", False),
    ("+, -, |, ,", "anything", True),                       # empty terms are ignored
    # the original monitors' syntax: a + inside a term joins words, signed words need no commas
    ("jordan+retro", "Air Jordan 4 Retro", True),
    ("jordan+retro", "Air Jordan 4", False),
    ("+jordan+retro, -gs", "Air Jordan 4 Retro GS", False),
    ("+dunk +low -kids", "Nike Dunk Low Panda", True),
    ("+dunk +low -kids", "Nike Dunk Low Kids", False),
    ("+dunk +low -kids", "Nike Dunk High", False),
    ("jordan|dunk -gs", "Air Jordan 1 GS", False),
    ("t-shirt", "Logo T-Shirt", True),                      # a sign inside a word is just text
])
def test_keyword_filter(keywords, text, expected):
    assert KeywordFilter.parse(keywords).matches(text) is expected


def test_empty_keywords_match_everything():
    for raw in ("", None, "  ", " , \n"):
        flt = KeywordFilter.parse(raw)
        assert flt.empty and flt.matches("anything") and flt.matches()
    assert not KeywordFilter.parse("dunk").empty


def test_keyword_filter_searches_all_given_texts():
    flt = KeywordFilter.parse("+dunk, +sb, -kids")
    assert flt.matches("Dunk Low Pro", "Nike SB")
    assert not flt.matches("Dunk Low Pro", "Nike SB", "Kids sizes")


@pytest.mark.parametrize("keywords, title", [
    ("boost", "adidas Ultraboost 1.0"),
    ("boost", "Adidas Hyperboost Euphoria"),
    ("fifty", "New Era 59FIFTY Fitted"),
    ("v2", "Yeezy Boost 350v2 Zebra"),
    ("5der", "SP5DER Web Hoodie"),
    ("dunk", "Nike Dunks"),
])
def test_wanted_words_match_inside_longer_words_like_the_original(keywords, title):
    assert KeywordFilter.parse(keywords).matches(title)


def test_unwanted_words_only_match_at_the_start_of_a_word():
    assert KeywordFilter.parse("jordan|dunk, -gs").matches("Air Jordan 1 High Kings")
    assert not KeywordFilter.parse("jordan|dunk, -gs").matches("Air Jordan 1 GS")
    assert not KeywordFilter.parse("dunk, -kid").matches("Dunk Low Kids")


# =====================================================================================
# Discord
# =====================================================================================
def embed_size(embed: dict) -> int:
    return (len(embed.get("title", "")) + len(embed.get("description", "")) + len(embed["footer"]["text"])
            + len(embed.get("author", {}).get("name", ""))
            + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", [])))


def test_build_payload_maps_an_alert_to_an_embed():
    alert = Alert(kind="restock", title="Dunk Low", url="https://kith.com/p", image="https://img.test/x.png",
                  price="$110", store="Kith", description="Back in stock")
    alert.add_field("Stock", "4/9").add_field("Skipped", "").add_field("Sizes", "9, 10", inline=False)
    alert.add_link("Product", "https://kith.com/p").add_link("Skipped", "")
    alert.fields.append({"name": "", "value": ""})
    payload = build_payload(alert, task_name="Kith task", username="Bot", avatar_url="https://img.test/a.png")
    embed = payload["embeds"][0]
    assert embed["title"] == "Dunk Low" and embed["url"] == "https://kith.com/p"
    assert embed["color"] == 0x2ECC71
    assert embed["author"] == {"name": "Restock · Kith"}
    assert embed["description"] == "Back in stock"
    assert embed["thumbnail"] == {"url": "https://img.test/x.png"}
    assert embed["fields"] == [
        {"name": "Price", "value": "$110", "inline": True},
        {"name": "Stock", "value": "4/9", "inline": True},
        {"name": "Sizes", "value": "9, 10", "inline": False},
        {"name": "\u200b", "value": "\u200b", "inline": True},  # Discord rejects empty names/values
        {"name": "Links", "value": "[Product](https://kith.com/p)", "inline": False},
    ]
    assert embed["footer"] == {"text": f"MonitorApp {__version__} · Kith task"}
    assert datetime.fromisoformat(embed["timestamp"]).tzinfo is not None
    assert payload["username"] == "Bot" and payload["avatar_url"] == "https://img.test/a.png"
    assert "content" not in payload and payload["allowed_mentions"] == {"parse": []}


def test_build_payload_minimal_alert():
    payload = build_payload(Alert(kind="sold_out", title=""))
    embed = payload["embeds"][0]
    assert embed["title"] == "Sold out"
    assert embed["footer"] == {"text": f"MonitorApp {__version__}"}
    assert not {"url", "description", "thumbnail", "fields"} & set(embed)
    assert "username" not in payload and "avatar_url" not in payload
    assert build_payload(Alert(kind="custom", title="x", color=0x123456))["embeds"][0]["color"] == 0x123456
    assert build_payload(Alert(kind="custom", title="x"))["embeds"][0]["color"] == 0x7289DA


def test_build_payload_truncates_to_discord_limits():
    alert = Alert(kind="info", title="T" * 300, description="D" * 5000, store="S" * 300, price="P" * 2000,
                  footer="F" * 3000)
    alert.add_field("N" * 300, "V" * 2000)
    payload = build_payload(alert, username="U" * 100, content="C" * 3000)
    embed = payload["embeds"][0]
    assert len(embed["title"]) == 256 and embed["title"].endswith("…")
    assert len(embed["description"]) <= 4096
    assert len(embed["author"]["name"]) == 256
    assert [len(f["value"]) for f in embed["fields"]] == [1024, 1024]
    assert len(embed["fields"][1]["name"]) == 256
    assert len(embed["footer"]["text"]) == 2048
    assert embed["footer"]["text"].startswith(f"MonitorApp {__version__} · FFF")
    assert len(payload["username"]) == 80 and len(payload["content"]) == 2000


def test_every_footer_names_the_version_that_sent_it():
    # Two MonitorApp copies posting to one channel can be told apart by the footer.
    assert __version__ and __version__ in build_payload(Alert(kind="new", title="x"))["embeds"][0]["footer"]["text"]
    task = build_payload(Alert(kind="new", title="x"), task_name="Rockstar Store · store.rockstargames.com")
    assert task["embeds"][0]["footer"] == {
        "text": f"MonitorApp {__version__} · Rockstar Store · store.rockstargames.com"}
    custom = build_payload(Alert(kind="new", title="x", footer="Custom"), task_name="ignored")
    assert custom["embeds"][0]["footer"] == {"text": f"MonitorApp {__version__} · Custom"}


def test_links_are_packed_into_few_fields_of_at_most_1024_chars():
    alert = Alert(kind="new", title="x")
    for i in range(60):
        alert.add_link(f"US {i}", f"https://kith.com/cart/{4400000000 + i}:1")
    alert.add_link("Too long", "https://kith.com/" + "x" * 1100)  # cannot fit any field: dropped
    fields = build_payload(alert)["embeds"][0]["fields"]
    assert len(fields) == 3
    assert [f["name"] for f in fields] == ["Links", "\u200b", "\u200b"]
    assert all(len(f["value"]) <= 1024 and not f["inline"] for f in fields)
    assert sum(f["value"].count("](") for f in fields) == 60
    assert fields[0]["value"].startswith("[US 0](https://kith.com/cart/4400000000:1) · [US 1](")


def test_embed_has_at_most_25_fields():
    alert = Alert(kind="new", title="x", price="$1")
    for i in range(30):
        alert.add_field(f"F{i}", "v")
    assert len(build_payload(alert)["embeds"][0]["fields"]) == 25


def test_link_labels_are_markdown_escaped():
    alert = Alert(kind="new", title="x").add_link("Size [10] (US) *new* _x_ ~y~ `z` |q|", "https://x.test/p")
    value = build_payload(alert)["embeds"][0]["fields"][0]["value"]
    assert value == r"[Size \[10\] \(US\) \*new\* \_x\_ \~y\~ \`z\` \|q\|](https://x.test/p)"


def test_mentions_only_ping_with_message_text():
    alert = Alert(kind="restock", title="x")
    assert build_payload(alert)["allowed_mentions"] == {"parse": []}
    payload = build_payload(alert, content="@everyone <@&123>")
    assert payload["content"] == "@everyone <@&123>"
    assert set(payload["allowed_mentions"]["parse"]) == {"everyone", "roles", "users"}


def test_embed_stays_within_discords_total_size_limit():
    alert = Alert(kind="restock", title="T" * 200, description="D" * 2000, store="Store")
    for i in range(8):
        alert.add_field(f"Sizes {i}", "V" * 900, inline=False)
    for i in range(40):
        alert.add_link(f"US {i}", f"https://kith.com/cart/{4400000000 + i}:1")
    embed = build_payload(alert, task_name="Kith")["embeds"][0]
    assert embed_size(embed) <= 6000
    assert embed["title"] == alert.title  # trimmed from the end, not the title


@pytest.mark.parametrize("url", [
    "https://discord.com/api/webhooks/123456789012345678/AbC-dEf_123",
    "https://discordapp.com/api/webhooks/1/abc",
    "https://ptb.discord.com/api/v10/webhooks/1/abc/",
    "https://canary.discord.com/api/webhooks/1/abc?thread_id=5&wait=true",
    "  https://discord.com/api/webhooks/1/abc \n",
])
def test_is_discord_webhook_accepts_real_webhooks(url):
    assert is_discord_webhook(url)


@pytest.mark.parametrize("url", [
    "", None, "http://discord.com/api/webhooks/1/abc", "https://discord.com/api/webhooks/abc/def",
    "https://evil.test/api/webhooks/1/abc", "https://discord.com.evil.test/api/webhooks/1/abc",
    "https://discord.com/api/webhooks/1/", "https://discord.com/api/webhooks/1/abc/extra",
    "https://discord.com/channels/1/2",
])
def test_is_discord_webhook_rejects_other_urls(url):
    assert not is_discord_webhook(url)


def test_mask_webhook_hides_the_token():
    masked = mask_webhook("https://discord.com/api/webhooks/123/abcdefSECRETtoken")
    assert masked == "https://discord.com/api/webhooks/123/abcd…"
    long_url = "https://example.test/" + "x" * 60
    assert mask_webhook(long_url) == long_url[:40] + "…"
    assert mask_webhook("https://x.test") == "https://x.test"
    assert mask_webhook("") == ""


class FakePoster:
    """Stands in for ``post_webhook``: answers from a script, then 204."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, float]] = []

    def __call__(self, url, payload, timeout=15):
        self.calls.append((url, payload, time.monotonic()))
        item = self.responses.pop(0) if self.responses else (204, {}, "")
        if isinstance(item, Exception):
            raise item
        return item


class FastClock:
    """``discord.time`` stand-in: records the sleeps asked for but barely sleeps."""

    monotonic = staticmethod(time.monotonic)

    def __init__(self):
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        time.sleep(min(seconds, 0.005))


def notifier(*responses, results: list | None = None) -> tuple[DiscordNotifier, FakePoster, list]:
    """A notifier with a scripted poster and quick retries. Pass ``results`` to collect
    (status, error) of every delivery outcome instead of the default failure log line."""
    logs: list[tuple[str, str]] = []
    poster = FakePoster(*responses)
    on_result = None if results is None else (lambda d, status, error: results.append((status, error)))
    n = DiscordNotifier(log=lambda level, msg: logs.append((level, msg)), poster=poster, on_result=on_result)
    n.RETRY_BASE_S = 0.02
    return n, poster, logs


WEBHOOK = "https://discord.com/api/webhooks/1/abc"


def test_notifier_waits_out_a_429_then_delivers():
    n, poster, logs = notifier((429, {}, json.dumps({"retry_after": 0.2, "global": False})))
    n.send(WEBHOOK, {"content": "hi"}, label="Task")
    wait_for(lambda: n.sent == 1)
    assert len(poster.calls) == 2 and poster.calls[1][1] == {"content": "hi"}
    assert poster.calls[1][2] - poster.calls[0][2] >= 0.19
    assert n.failed == 0
    assert [lvl for lvl, _ in logs] == ["warning"] and "rate limit" in logs[0][1]


def test_notifier_uses_the_retry_after_header_without_a_json_body():
    n, poster, logs = notifier((429, {"retry-after": "0.3"}, "<html>slow down</html>"))
    n.send(WEBHOOK, {})
    wait_for(lambda: n.sent == 1)
    assert poster.calls[1][2] - poster.calls[0][2] >= 0.29


def test_notifier_respects_an_exhausted_rate_limit_bucket():
    n, poster, _ = notifier((204, {"x-ratelimit-remaining": "0", "x-ratelimit-reset-after": "0.3"}, ""))
    n.send(WEBHOOK, {"n": 1})
    n.send(WEBHOOK, {"n": 2})
    wait_for(lambda: n.sent == 2)
    assert poster.calls[1][2] - poster.calls[0][2] >= 0.29


@pytest.mark.parametrize("status, error", [(500, "HTTP 500: Bad Gateway"), (502, "HTTP 502: Bad Gateway"),
                                           (0, "Couldn't reach Discord (Bad Gateway)")])
def test_notifier_retries_server_and_network_errors(status, error):
    results: list = []
    n, poster, logs = notifier((status, {}, "Bad Gateway"), (status, {}, "Bad Gateway"), results=results)
    n.send(WEBHOOK, {})
    wait_for(lambda: n.sent == 1)
    assert len(poster.calls) == 3 and n.failed == 0
    gaps = [b[2] - a[2] for a, b in zip(poster.calls, poster.calls[1:])]
    assert gaps[0] >= 0.02 and gaps[1] >= 0.04  # doubling delays
    assert results == [("retrying", error), ("retrying", error), ("sent", "")]
    assert logs == []


def test_a_server_error_without_a_body_still_says_what_went_wrong():
    results: list = []
    n, poster, _ = notifier((503, {}, ""), results=results)
    n.send(WEBHOOK, {})
    wait_for(lambda: n.sent == 1)
    assert results == [("retrying", "HTTP 503: Service Unavailable"), ("sent", "")]


def test_a_discord_outage_is_retried_until_it_recovers():
    n, poster, logs = notifier(*[(503, {}, "upstream outage")] * 5, results=[])
    n.send(WEBHOOK, {"n": 1})
    wait_for(lambda: n.sent == 1, timeout=10)
    assert len(poster.calls) == 6 and n.failed == 0


def test_an_alert_waiting_for_a_retry_does_not_hold_up_fresh_ones():
    def poster(url, payload, timeout=15):
        calls.append(url)
        return (503, {}, "down") if url.endswith("/dead") else (204, {}, "")

    calls: list[str] = []
    n = DiscordNotifier(log=lambda level, msg: None, poster=poster)
    n.RETRY_BASE_S = 60.0
    n.send(WEBHOOK + "/dead", {})
    n.send(WEBHOOK, {})
    wait_for(lambda: n.sent == 1)
    assert calls == [WEBHOOK + "/dead", WEBHOOK] and n.pending() == 1


@pytest.mark.parametrize("status", [400, 401, 404])
def test_notifier_gives_up_on_a_client_error_and_logs_it_once(status):
    body = json.dumps({"message": "Invalid Form Body", "code": 50035, "errors": {"embeds": "too long"}})
    n, poster, logs = notifier((status, {}, body))
    n.send(WEBHOOK, {}, label="Kith task")
    wait_for(lambda: n.failed == 1)
    time.sleep(0.05)
    assert len(poster.calls) == 1 and n.sent == 0
    assert len(logs) == 1 and logs[0][0] == "error"
    assert "for Kith task" in logs[0][1] and f"HTTP {status}: Invalid Form Body" in logs[0][1]


def test_notifier_gives_up_once_the_retry_window_is_over():
    n, poster, logs = notifier(*[(503, {}, "unavailable")] * 1000)
    n.RETRY_FOR_S = 0.15
    n.send(WEBHOOK, {}, label="T")
    wait_for(lambda: n.failed == 1)
    assert len(poster.calls) > 2 and n.pending() == 0
    assert [lvl for lvl, _ in logs] == ["error"] and "HTTP 503" in logs[0][1] and "gave up" in logs[0][1]


def test_a_429_that_keeps_coming_back_counts_as_failing():
    results: list = []
    limited = (429, {}, json.dumps({"retry_after": 0.01}))
    n, poster, _ = notifier(*[limited] * DiscordNotifier.MAX_RATE_LIMITS, results=results)
    n.send(WEBHOOK, {})
    wait_for(lambda: n.sent == 1)
    assert results == [("retrying", "Discord keeps rate-limiting this webhook"), ("sent", "")]


def test_notifier_survives_a_crashing_poster():
    n, poster, logs = notifier(RuntimeError("boom"))
    n.send(WEBHOOK, {"n": 1})
    n.send(WEBHOOK, {"n": 2})
    wait_for(lambda: n.sent == 1)
    assert n.failed == 1 and logs == [("error", "Discord webhook failed: Unexpected error: RuntimeError: boom")]


def test_flush_sends_what_is_queued_before_quitting():
    n, poster, _ = notifier((429, {}, json.dumps({"retry_after": 0.3})))
    n.send(WEBHOOK, {"n": 1})
    n.send(WEBHOOK, {"n": 2})
    assert n.flush(5) == []
    assert n.sent == 2 and [c[1] for c in poster.calls] == [{"n": 1}, {"n": 1}, {"n": 2}]


def test_flush_returns_what_could_not_be_sent_in_time():
    n, poster, _ = notifier(*[(503, {}, "down")] * 100)
    n.RETRY_BASE_S = 60.0
    n.send(WEBHOOK, {"n": 1}, label="T", meta={"alert_id": 7})
    wait_for(lambda: poster.calls)
    n.send(WEBHOOK, {"n": 2})
    left = n.flush(0.3)
    assert [(d["payload"], d["label"], d["meta"]) for d in left] == [({"n": 1}, "T", {"alert_id": 7}),
                                                                    ({"n": 2}, "", {})]
    assert all(isinstance(d["created"], int) for d in left)
    n.send(WEBHOOK, {"n": 3})
    time.sleep(0.1)
    assert len(poster.calls) == 3  # retried both once while quitting, then nothing more


class SlowPoster(FakePoster):
    """A ``FakePoster`` whose every post takes ``delay`` seconds; records the timeouts asked for."""

    def __init__(self, delay: float, *responses):
        super().__init__(*responses)
        self.delay = delay
        self.timeouts: list[float] = []

    def __call__(self, url, payload, timeout=15):
        self.timeouts.append(timeout)
        time.sleep(self.delay)
        return super().__call__(url, payload, timeout)


def slow_notifier(delay: float) -> tuple[DiscordNotifier, SlowPoster, list]:
    results: list = []
    poster = SlowPoster(delay)
    n = DiscordNotifier(log=lambda level, msg: None, poster=poster,
                        on_result=lambda d, status, error: results.append((d.payload, status)))
    return n, poster, results


def test_flush_waits_for_the_post_in_flight_instead_of_saving_it_for_the_next_start():
    n, poster, results = slow_notifier(0.5)
    n.send(WEBHOOK, {"n": 1})
    wait_for(lambda: poster.timeouts)
    left = n.flush(0.2)
    time.sleep(0.5)  # in case the post finishes after flush() gave up on it
    delivered = [payload for payload, status in results if status == "sent"]
    assert not (delivered and left), "the alert was delivered and also saved to the outbox"
    assert delivered == [{"n": 1}] and left == []


def test_while_quitting_a_post_may_not_take_longer_than_the_time_left():
    n, poster, _ = slow_notifier(0.3)
    n.send(WEBHOOK, {"n": 1})
    wait_for(lambda: poster.timeouts)
    n.send(WEBHOOK, {"n": 2})
    assert n.flush(0.5) == []
    assert poster.timeouts[0] == 15.0 and poster.timeouts[1] <= DiscordNotifier.INFLIGHT_GRACE_S / 2


def test_a_post_still_in_flight_after_the_grace_is_saved_for_the_next_start():
    n, poster, results = slow_notifier(0.6)
    n.INFLIGHT_GRACE_S = 0.1
    n.send(WEBHOOK, {"n": 1})
    n.send(WEBHOOK, {"n": 2})
    wait_for(lambda: poster.timeouts)
    left = n.flush(0.1)
    assert [d["payload"] for d in left] == [{"n": 1}, {"n": 2}]  # unknown outcome: at least once
    time.sleep(0.7)
    assert len(poster.timeouts) == 1  # nothing new was started after flush()


def test_send_now(monkeypatch):
    clock = FastClock()
    monkeypatch.setattr(discord, "time", clock)
    n, poster, _ = notifier((204, {}, ""), (404, {}, json.dumps({"message": "Unknown Webhook", "code": 10015})))
    assert n.send_now(WEBHOOK, {}) == (True, "Sent")
    assert n.send_now(WEBHOOK, {}) == (False, "HTTP 404: Unknown Webhook")
    assert n.send_now("", {}) == (False, "No webhook URL set")
    n, poster, _ = notifier((429, {}, json.dumps({"retry_after": 0.05})), (200, {}, "{}"))
    assert n.send_now(WEBHOOK, {}) == (True, "Sent") and len(poster.calls) == 2
    assert clock.sleeps == [0.25]  # waited out the 429 (at least 0.25 s)
    n, poster, _ = notifier(*[(429, {}, json.dumps({"retry_after": 0.01}))] * 3)
    ok, msg = n.send_now(WEBHOOK, {})
    assert not ok and "Rate limited" in msg
    n, _, _ = notifier((403, {}, "error code: 1010"))
    assert n.send_now(WEBHOOK, {}) == (False, "HTTP 403: blocked by Discord's firewall (error 1010)")


# =====================================================================================
# HTTP client
# =====================================================================================
PAGE = ("<html>" + "Hello gzip " * 200 + "</html>").encode()


def web_app(h):
    path, _, query = h.path.partition("?")
    if path == "/echo":
        n = int(h.headers.get("Content-Length") or 0)
        return json_response({"method": h.command, "query": query, "cookie": h.headers.get("Cookie", ""),
                              "ctype": h.headers.get("Content-Type", ""),
                              "body": h.rfile.read(n).decode() if n else ""})
    if path == "/set-cookie":
        return 200, {"Set-Cookie": "session=abc123; Path=/", "Content-Type": "text/plain"}, b"ok"
    if path == "/gzip":
        return 200, {"Content-Encoding": "gzip", "Content-Type": "text/html"}, gzip.compress(PAGE)
    if path == "/latin1":
        return 200, {"Content-Type": "text/plain; charset=ISO-8859-1"}, "café".encode("latin-1")
    if path == "/redirect":
        return 302, {"Location": "/echo?from=redirect"}, b""
    if path.startswith("/status/"):
        status = int(path.rsplit("/", 1)[1])
        headers = {"Retry-After": "7"} if status == 429 else {}
        return status, {"Content-Type": "text/plain", **headers}, b"status"
    return 404, {"Content-Type": "text/plain"}, b"not found"


@pytest.fixture
def web():
    with serve(web_app) as base:
        yield base


@BACKENDS
def test_params_are_merged_into_the_query(web, prefer):
    client = HttpClient(prefer=prefer, timeout=5)
    assert client.backend == prefer
    data = client.get(f"{web}/echo?a=1", params={"b": "x y", "c": [1, 2]}).json()
    assert data["query"] == "a=1&b=x+y&c=1&c=2"
    assert client.get(f"{web}/echo", params={"page": 2}).json()["query"] == "page=2"


@BACKENDS
def test_post_json(web, prefer):
    resp = HttpClient(prefer=prefer, timeout=5).post(f"{web}/echo", json={"a": [1, "é"]})
    data = resp.json()
    assert data["method"] == "POST" and json.loads(data["body"]) == {"a": [1, "é"]}
    assert data["ctype"].startswith("application/json")


@BACKENDS
def test_compressed_pages_are_decoded(web, prefer):
    resp = HttpClient(prefer=prefer, timeout=5).get(f"{web}/gzip")
    assert resp.content == PAGE and resp.text.startswith("<html>Hello gzip")


def test_decompress_handles_gzip_and_both_deflate_flavours():
    raw = b"x" * 1000
    deflater = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = deflater.compress(raw) + deflater.flush()
    assert _decompress(gzip.compress(raw), {"Content-Encoding": "gzip"}) == raw
    assert _decompress(zlib.compress(raw), {"content-encoding": "deflate"}) == raw
    assert _decompress(raw_deflate, {"Content-Encoding": "deflate"}) == raw
    assert _decompress(b"not gzip", {"Content-Encoding": "gzip"}) == b"not gzip"
    assert _decompress(raw, {}) == raw


def test_decompress_survives_a_truncated_gzip_body():
    truncated = gzip.compress(b"x" * 1000)[:-12]
    assert isinstance(_decompress(truncated, {"Content-Encoding": "gzip"}), bytes)


@BACKENDS
def test_cookies_persist_between_requests(web, prefer):
    client = HttpClient(prefer=prefer, timeout=5)
    assert client.get(f"{web}/echo").json()["cookie"] == ""
    client.get(f"{web}/set-cookie")
    assert "session=abc123" in client.get(f"{web}/echo").json()["cookie"]
    assert HttpClient(prefer=prefer, timeout=5).get(f"{web}/echo").json()["cookie"] == ""  # per client


@BACKENDS
def test_each_proxy_keeps_its_own_cookies(prefer):
    # One visitor's cookies arriving from several IPs at once gets a bot check (HTTP 403) from Shopify.
    seen: dict[str, list[str]] = {"one": [], "two": []}

    def proxy_app(name):
        def app(h):
            seen[name].append(h.headers.get("Cookie", ""))
            return 200, {"Set-Cookie": f"visitor={name}; Path=/", "Content-Type": "text/plain"}, b"ok"
        return app

    with serve(proxy_app("one")) as one, serve(proxy_app("two")) as two:
        client = HttpClient(rotator=ProxyRotator([one.split("//")[1], two.split("//")[1]]), prefer=prefer, timeout=5)
        for _ in range(6):
            assert client.get("http://shop.invalid/products.json").status == 200
        client.close()
    assert seen == {"one": ["", "visitor=one", "visitor=one"], "two": ["", "visitor=two", "visitor=two"]}


@pytest.mark.skipif(not HAVE_CURL_CFFI, reason="needs curl_cffi")
def test_open_sessions_are_capped_with_a_long_proxy_list(monkeypatch):
    monkeypatch.setattr("monitorapp.http.MAX_SESSIONS", 2)
    client = HttpClient(prefer="curl_cffi")
    a, b, c = (Proxy("http", f"10.0.0.{n}", 80) for n in (1, 2, 3))
    first = client._session_for(a)
    client._session_for(b)
    assert client._session_for(a) is first  # just used, so b is the one to go
    client._session_for(c)
    assert list(client._sessions) == [a, c]
    client.close()
    assert not client._sessions


@BACKENDS
def test_response_basics(web, prefer):
    resp = HttpClient(prefer=prefer, timeout=5).get(f"{web}/latin1")
    assert resp.status == 200 and resp.ok
    assert resp.text == "café"
    assert resp.headers["content-type"] == "text/plain; charset=ISO-8859-1"  # keys lower-cased
    assert resp.elapsed_ms >= 0 and resp.proxy is None
    assert resp.raise_for_status() is resp


@BACKENDS
def test_redirects_are_followed(web, prefer):
    resp = HttpClient(prefer=prefer, timeout=5).get(f"{web}/redirect")
    assert resp.status == 200 and resp.json()["query"] == "from=redirect"
    assert resp.url.endswith("/echo?from=redirect")


def test_urllib_honours_allow_redirects_false(web):
    resp = HttpClient(prefer="urllib", timeout=5).get(f"{web}/redirect", allow_redirects=False)
    assert resp.status == 302 and resp.headers["location"] == "/echo?from=redirect"


@BACKENDS
def test_raise_for_status(web, prefer):
    client = HttpClient(prefer=prefer, timeout=5)
    with pytest.raises(RateLimited) as err:
        client.get(f"{web}/status/429").raise_for_status()
    assert err.value.status == 429 and err.value.retry_after == 7
    assert str(err.value) == f"HTTP 429 (rate limited) from {web[7:]}/status/429, retry after 7s"
    with pytest.raises(RateLimited) as err:
        client.get(f"{web}/status/430").raise_for_status()
    assert err.value.status == 430 and err.value.retry_after is None and "(blocked)" in str(err.value)
    with pytest.raises(HttpError) as err:
        client.get(f"{web}/status/404").raise_for_status()
    assert not isinstance(err.value, RateLimited)
    assert err.value.status == 404 and str(err.value) == f"HTTP 404 from {web[7:]}/status/404"
    with pytest.raises(HttpError, match="HTTP 503"):
        client.get(f"{web}/status/503").raise_for_status()


@BACKENDS
def test_closed_port_gives_a_plain_english_network_error(prefer):
    with pytest.raises(NetworkError) as err:
        HttpClient(prefer=prefer, timeout=5).get(f"http://127.0.0.1:{closed_port()}/")
    assert str(err.value).startswith("Couldn't connect")
    assert "Errno" not in str(err.value) and "Traceback" not in str(err.value)


@BACKENDS
def test_a_silent_server_times_out(prefer):
    with socket.socket() as listener:  # accepts connections (backlog) but never answers
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        start = time.monotonic()
        with pytest.raises(NetworkError, match="Timed out"):
            HttpClient(prefer=prefer, timeout=0.3).get(f"http://127.0.0.1:{listener.getsockname()[1]}/")
        assert time.monotonic() - start < 3


def one_shot_server(reply: bytes) -> tuple[socket.socket, str]:
    """A server that answers one connection with raw bytes, then hangs up."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def run():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(reply)

    threading.Thread(target=run, daemon=True).start()
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}/"


@pytest.mark.parametrize("reply", [b"garbage\r\n\r\n",
                                   b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\ncut short"])
def test_urllib_reports_broken_responses_as_network_errors(reply):
    listener, url = one_shot_server(reply)
    with listener, pytest.raises(NetworkError):
        HttpClient(prefer="urllib", timeout=5).get(url)


@BACKENDS
def test_proxy_password_never_appears_in_errors(prefer):
    port = closed_port()
    rotator = ProxyRotator([f"http://user:p%40ss%3AS3cretPW@127.0.0.1:{port}"])
    client = HttpClient(rotator=rotator, prefer=prefer, timeout=5)
    with pytest.raises(NetworkError) as err:
        client.get("http://shop.invalid/products.json")
    message = str(err.value)
    assert "S3cretPW" not in message and "p@ss" not in message and "%40" not in message
    assert message.startswith("Couldn't connect") and f"via proxy user:***@127.0.0.1:{port}" in message
    # ...and the dead proxy is benched for 30 s.
    proxy = rotator.proxies[0]
    assert 25 < rotator._bad_until[proxy] - time.monotonic() <= 30


@BACKENDS
def test_a_proxy_answering_429_is_benched_for_retry_after(prefer):
    seen: list[str] = []

    def proxy_app(h):
        seen.append(h.path)
        return 429, {"Retry-After": "7", "Content-Type": "text/plain"}, b"slow down"

    with serve(proxy_app) as one, serve(proxy_app) as two:
        lines = [one.split("//")[1], two.split("//")[1]]
        rotator = ProxyRotator(lines)
        client = HttpClient(rotator=rotator, prefer=prefer, timeout=5)
        resp = client.get("http://shop.invalid/products.json")
        assert resp.status == 429 and resp.proxy is client.last_proxy
        assert seen == ["http://shop.invalid/products.json"]  # absolute-form: it went through the proxy
        benched = client.last_proxy
        assert 6 < rotator._bad_until[benched] - time.monotonic() <= 7
        assert benched not in [rotator.next() for _ in range(4)]
        with pytest.raises(RateLimited):
            resp.raise_for_status()


def test_socks_proxies_need_curl_cffi_with_urllib():
    client = HttpClient(rotator=ProxyRotator(["socks5://127.0.0.1:1080"]), prefer="urllib", timeout=5)
    with pytest.raises(NetworkError, match="socks5 proxies need curl_cffi"):
        client.get("http://shop.invalid/")


@BACKENDS
def test_a_site_cannot_redirect_a_monitor_to_this_computer(web, prefer, monkeypatch):
    # Pretend 127.0.0.1 is a remote store and "localhost" is this computer (where the
    # app's API, with the webhook URL and proxy passwords, listens).
    monkeypatch.setattr(http_mod, "_is_loopback_host", lambda host: host == "localhost")
    port = web.rsplit(":", 1)[1]
    with serve(lambda h: (302, {"Location": f"http://localhost:{port}/echo"}, b"")) as store:
        with pytest.raises(HttpError, match=r"Refused a redirect from .* to this computer \(localhost:"):
            HttpClient(prefer=prefer, timeout=5).get(f"{store}/product")


@pytest.mark.parametrize("host, loopback", [
    ("localhost", True), ("app.localhost", True), ("127.0.0.1", True), ("127.1", True), ("2130706433", True),
    ("::1", True), ("::ffff:127.0.0.1", True), ("0.0.0.0", True), ("example.com", False), ("10.0.0.1", False),
    ("", False), (None, False)])
def test_loopback_hosts(host, loopback):
    assert http_mod._is_loopback_host(host) is loopback


@BACKENDS
def test_lone_surrogates_in_a_stores_json_are_replaced(prefer):
    body = b'{"name": "Test Store \\ud83d", "pair": "\\ud83d\\ude00", "list": [{"\\udc00k": "v"}]}'
    with serve(lambda h: (200, {"Content-Type": "application/json"}, body)) as base:
        data = HttpClient(prefer=prefer, timeout=5).get(base).json()
    assert data == {"name": "Test Store \ufffd", "pair": "\U0001f600", "list": [{"\ufffdk": "v"}]}


def test_json_files_survive_lone_surrogates(tmp_path):
    path = tmp_path / "x.json"
    util_mod.write_json(path, {"t": "half an emoji \ud83d", "e": "é"})
    assert util_mod.read_json(path, None) == {"t": "half an emoji \ud83d", "e": "é"}
    util_mod.write_json(path, {"e": "é"})
    assert "é" in path.read_text("utf-8")  # still readable when it can be
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]  # no temp file left behind


@pytest.mark.parametrize("platform, prefix, executable, expected", [
    ("win32", "/app/.venv", "/app/.venv/Scripts/python.exe", r".venv\Scripts\python -m pip install curl_cffi"),
    ("darwin", "/app/.venv", "/app/.venv/bin/python", ".venv/bin/python -m pip install curl_cffi"),
    ("win32", "/py", "/py/python.exe", "py -m pip install curl_cffi"),
    ("linux", "/usr", "/usr/bin/python3", "python3 -m pip install curl_cffi"),
    ("win32", "/my env", "/my env/Scripts/python.exe", '"/my env/Scripts/python.exe" -m pip install curl_cffi'),
])
def test_the_curl_cffi_install_command_targets_the_running_python(platform, prefix, executable, expected):
    base = "/py" if platform == "win32" else "/usr"
    assert curl_cffi_install_command(platform, prefix, base, executable, "/app") == expected


# =====================================================================================
# engine
# =====================================================================================
EVENTS: list[tuple[str, str]] = []


class DummyMonitor(BaseMonitor):
    """check() counts in its state and alerts on the 2nd check; it can be told to fail,
    or to be slow (an in-flight request that ignores Stop) from a given check on."""

    type_id = "dummy_test"
    name = "Dummy"
    description = "Test plugin"
    default_delay_ms = 30
    min_delay_ms = 10
    fields = [
        Field("url", "Item", required=True, multi=True),
        Field("fail", "Fail with", kind="select", default="", options=[
            {"value": v, "label": v} for v in ("", "monitor", "http", "ratelimit", "value", "setup", "network_then_ratelimit")]),
        Field("fail_times", "Fail this many checks", kind="number", default=0),
        Field("repeat", "Alert on every check after the first", kind="toggle", default=False),
        Field("content", "Message text"),
        Field("slow_ms", "Each check takes this long", kind="number", default=0),
        Field("slow_from", "...from this check on", kind="number", default=1),
    ]

    @classmethod
    def validate(cls, config):
        out = super().validate(config)
        if out["url"] == "bad":
            raise ValueError("That item doesn't exist")
        return out

    @classmethod
    def target_label(cls, config):
        return config["url"]

    def __init__(self, ctx):
        super().__init__(ctx)
        self.calls = 0
        self.setups = 0

    def setup(self):
        self.setups += 1
        EVENTS.append((self.ctx.task_id, "setup"))
        if self.config["fail"] == "setup" and self.setups == 1:
            raise MonitorError("store is down")

    def check(self):
        self.calls += 1
        if self.config["slow_ms"] and self.state.get("n", 0) + 1 >= self.config["slow_from"]:
            EVENTS.append((self.ctx.task_id, f"slow check {self.state.get('n', 0) + 1}"))
            time.sleep(self.config["slow_ms"] / 1000)  # like a request through a slow proxy
        fail = self.config["fail"]
        if fail == "network_then_ratelimit" and self.calls <= self.config["fail_times"]:
            raise NetworkError("connection reset") if self.calls == 1 else RateLimited(429, "https://store.test/x", 3)
        if fail and fail != "setup" and self.calls <= self.config["fail_times"]:
            raise {"monitor": MonitorError("store is password protected"),
                   "http": HttpError(503, "https://store.test/x"),
                   "ratelimit": RateLimited(429, "https://store.test/x", 3),
                   "value": ValueError("bad data")}[fail]
        n = self.state.get("n", 0) + 1
        self.state["n"] = n
        self.ctx.save_state()
        self.ctx.set_status(f"Checked {n} times")
        if n == 2 or (self.config["repeat"] and n > 2):
            self.alert(Alert(kind="restock", title=f"Item {self.config['url']}", url="https://store.test/item",
                             price="$10", content=self.config["content"]))

    def teardown(self):
        EVENTS.append((self.ctx.task_id, "teardown"))


@pytest.fixture
def dummy():
    register(DummyMonitor)
    EVENTS.clear()
    yield DummyMonitor
    monitors_base._REGISTRY.pop("dummy_test", None)


@pytest.fixture
def data_dir(tmp_path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def make_engine(data_dir, dummy):
    engines: list[Engine] = []

    def make() -> Engine:
        eng = Engine(Storage(data_dir))
        engines.append(eng)
        return eng

    yield make
    for eng in engines:
        eng.shutdown(timeout=2)


@pytest.fixture
def eng(make_engine) -> Engine:
    return make_engine()


@pytest.fixture
def fast_backoff(monkeypatch):
    monkeypatch.setattr(engine_mod, "_backoff", lambda failures, delay_s: 0.02)


class FakeDiscord:
    """A webhook endpoint on 127.0.0.1 that records what it is sent."""

    def __init__(self):
        self.posts: list[tuple[str, dict]] = []
        self.status = 204
        self.body = b""

    def __call__(self, h):
        n = int(h.headers.get("Content-Length") or 0)
        self.posts.append((h.path, json.loads(h.rfile.read(n) or b"null")))
        return self.status, {"Content-Type": "application/json"}, self.body


@pytest.fixture
def fake_discord():
    hook = FakeDiscord()
    with serve(hook) as base:
        hook.base = base
        yield hook


def add(eng: Engine, url: str = "item-1", **kw) -> dict:
    config = {"url": url, **kw.pop("config", {})}
    return eng.create_tasks({"type": "dummy_test", "config": config, "delay_ms": 20, **kw})[0]


def task_logs(eng: Engine, tid: str | None = None, level: str | None = None) -> list[str]:
    return [e["msg"] for e in list(eng.bus.logs)
            if (tid is None or e["task_id"] == tid) and (level is None or e["level"] == level)]


def state_file(data_dir: Path, tid: str) -> Path:
    return data_dir / "state" / f"{tid}.json"


def stopped(eng: Engine, tid: str) -> bool:
    return tid not in eng.runners and eng.get_task(tid)["status"] in ("idle", "error")


def saved_n(data_dir: Path, tid: str) -> int:
    """How many checks the task's saved state has counted (0 if there is none)."""
    try:
        return json.loads(state_file(data_dir, tid).read_text("utf-8")).get("n", 0)
    except (OSError, ValueError):
        return 0


def slow_checks(tid: str) -> list[str]:
    return [ev for t, ev in EVENTS if t == tid and ev.startswith("slow check")]


def test_create_task(eng, data_dir):
    view = add(eng, "  item-1 ", name="  My task ")
    assert view["id"].startswith("t_") and len(view["id"]) == 12
    assert {k: view[k] for k in ("type", "type_name", "name", "target", "delay_ms", "running", "status",
                                 "proxy_list_id", "webhook_url", "checks", "alerts", "errors")} == {
        "type": "dummy_test", "type_name": "Dummy", "name": "My task", "target": "item-1", "delay_ms": 20,
        "running": False, "status": "idle", "proxy_list_id": None, "webhook_url": "", "checks": 0,
        "alerts": 0, "errors": 0}
    assert view["config"] == {"url": "item-1", "fail": "", "fail_times": 0, "repeat": False, "content": "",
                              "slow_ms": 0, "slow_from": 1}
    saved = json.loads((data_dir / "tasks.json").read_text("utf-8"))
    assert [t["id"] for t in saved] == [view["id"]]
    assert "Added task “My task”" in task_logs(eng, view["id"])
    assert add(eng, "item-2")["name"] == "Dummy · item-2"  # default name from the target


def test_create_one_task_per_line(eng):
    views = eng.create_tasks({"type": "dummy_test", "config": {"url": "a\r\n\n  b \nc"}, "name": "ignored"})
    assert [(v["target"], v["name"]) for v in views] == [("a", "Dummy · a"), ("b", "Dummy · b"),
                                                         ("c", "Dummy · c")]
    assert [t["id"] for t in eng.list_tasks()] == [v["id"] for v in views]


@pytest.mark.parametrize("payload, message", [
    ({"type": "nope", "config": {"url": "x"}}, "Unknown store type 'nope'"),
    ({"type": "dummy_test", "config": {"url": "  "}}, "Item is required"),
    ({"type": "dummy_test", "config": {"url": "bad"}}, "That item doesn't exist"),
    ({"type": "dummy_test", "config": {"url": "a\nbad\nc"}}, "Line 2: That item doesn't exist"),
    ({"type": "dummy_test", "config": {"url": "\n".join(f"i{n}" for n in range(201))}}, "more than 200 lines"),
    ({"type": "dummy_test", "config": "url=x"}, "config must be an object"),
    ({"type": "dummy_test", "config": {"url": "x", "fail_times": "many"}}, "must be a number"),
    ({"type": "dummy_test", "config": {"url": "x"}, "proxy_list_id": "p_gone"}, "proxy list no longer exists"),
    ({"type": "dummy_test", "config": {"url": "x"}, "webhook_url": "discord.com/api/webhooks/1/a"},
     "should start with https://"),
])
def test_create_rejects_bad_input_with_a_400(eng, payload, message):
    with pytest.raises(ApiError, match=message) as err:
        eng.create_tasks(payload)
    assert err.value.status == 400
    assert eng.list_tasks() == []  # nothing half-created


def test_delay_is_clamped_to_the_store_types_limits(eng):
    assert eng.create_tasks({"type": "dummy_test", "config": {"url": "a"}, "delay_ms": 1})[0]["delay_ms"] == 10
    assert eng.create_tasks({"type": "dummy_test", "config": {"url": "a"},
                             "delay_ms": 10 ** 12})[0]["delay_ms"] == MAX_DELAY_MS
    assert eng.create_tasks({"type": "dummy_test", "config": {"url": "a"}})[0]["delay_ms"] == 30


def test_run_baseline_then_alert_then_stop(eng, data_dir):
    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= 3)
    view = eng.get_task(tid)
    assert view["running"] and view["status"] == "running" and view["alerts"] == 1
    assert view["status_text"].startswith("Checked") and view["last_check"] and view["started_at"]
    alerts = eng.list_alerts()
    assert len(alerts) == 1
    assert {k: alerts[0][k] for k in ("task_id", "task_name", "type", "type_name", "kind", "kind_label",
                                      "title", "store", "price")} == {
        "task_id": tid, "task_name": "Dummy · item-1", "type": "dummy_test", "type_name": "Dummy",
        "kind": "restock", "kind_label": "Restock", "title": "Item item-1", "store": "item-1", "price": "$10"}
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    assert not eng.get_task(tid)["running"] and eng.get_task(tid)["status_text"] == ""
    assert EVENTS == [(tid, "setup"), (tid, "teardown")]
    assert json.loads(state_file(data_dir, tid).read_text("utf-8"))["n"] >= 3
    assert task_logs(eng, tid)[-1] == "Stopped"


def test_update_delay_keeps_state_but_new_config_wipes_it(eng, data_dir):
    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= 3)
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    saved = json.loads(state_file(data_dir, tid).read_text("utf-8"))
    checks = eng.get_task(tid)["checks"]

    view = eng.update_task(tid, {"delay_ms": 25})
    assert view["delay_ms"] == 25 and view["checks"] == checks and not view["running"]
    assert json.loads(state_file(data_dir, tid).read_text("utf-8")) == saved

    view = eng.update_task(tid, {"config": {"url": "item-1", "repeat": True}})
    assert view["config"]["repeat"] is True and view["checks"] == 0 and view["alerts"] == 0
    assert not state_file(data_dir, tid).exists()
    with pytest.raises(ApiError) as err:
        eng.update_task("t_missing", {})
    assert err.value.status == 404
    with pytest.raises(ApiError, match="Item is required"):
        eng.update_task(tid, {"config": {"url": ""}})


def test_updating_a_running_task_restarts_it(eng):
    tid = add(eng, start=True)["id"]
    wait_for(lambda: len(eng.list_alerts()) == 1 and eng.get_task(tid)["checks"] >= 3)
    eng.update_task(tid, {"delay_ms": 15})        # restart, same state: no new baseline/alert
    wait_for(lambda: sum(m.startswith("Starting · ") and m.endswith("every 0.015s") for m in task_logs(eng, tid)))
    checks = eng.get_task(tid)["checks"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= checks + 3)
    assert len(eng.list_alerts()) == 1
    eng.update_task(tid, {"config": {"url": "item-1", "content": "new"}})  # state wiped: fresh baseline
    wait_for(lambda: len(eng.list_alerts()) == 2)
    assert eng.get_task(tid)["running"] and eng.get_task(tid)["alerts"] == 1
    assert eng.update_task(tid, {"name": "Renamed"})["name"] == "Renamed"
    assert eng.update_task(tid, {"name": ""})["name"] == "Dummy · item-1"


def test_a_stopping_runner_cannot_write_old_state_back_after_a_config_change(eng, data_dir):
    # Stop, Start, then a new store URL while the old runner is still in a request: the
    # old runner's final save must not bring the old store's state back.
    tid = add(eng, start=True, config={"slow_ms": 400, "slow_from": 3})["id"]
    wait_for(lambda: slow_checks(tid))           # check 3 in flight; 2 already counted
    eng.stop_task(tid)
    eng.start_task(tid)                          # the new runner waits for the old one
    eng.update_task(tid, {"config": {"url": "item-2"}})
    wait_for(lambda: eng.get_task(tid)["alerts"] == 1)  # fresh baseline: alerts on its 2nd check
    assert [a["title"] for a in eng.list_alerts()] == ["Item item-2", "Item item-1"]
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    assert saved_n(data_dir, tid) == eng.get_task(tid)["checks"]  # only the new store's checks


def test_deleting_a_task_while_its_old_runner_is_in_a_request_leaves_no_state(eng, data_dir):
    tid = add(eng, start=True, config={"slow_ms": 300, "slow_from": 2})["id"]
    wait_for(lambda: slow_checks(tid))
    eng.stop_task(tid)
    eng.start_task(tid)
    eng.delete_tasks([tid])
    wait_for(lambda: (tid, "teardown") in EVENTS)
    time.sleep(0.1)
    assert not state_file(data_dir, tid).exists()


def test_an_alert_found_while_restarting_still_goes_out(eng, data_dir):
    # The old runner is in its 2nd check (the one that alerts) when the task restarts.
    tid = add(eng, start=True, config={"slow_ms": 300, "slow_from": 2})["id"]
    wait_for(lambda: slow_checks(tid))
    eng.update_task(tid, {"name": "Renamed"})    # a restart that keeps the state
    wait_for(lambda: len(eng.list_alerts()) == 1)
    assert eng.list_alerts()[0]["task_name"] == "Renamed"
    wait_for(lambda: eng.get_task(tid)["checks"] >= 2)   # the new runner carried on from that state
    assert len(eng.list_alerts()) == 1 and eng.get_task(tid)["alerts"] == 1


def test_the_state_is_saved_right_after_a_check_that_alerted(eng, data_dir):
    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.list_alerts())
    wait_for(lambda: saved_n(data_dir, tid) >= 2, timeout=1)  # not up to 5 s later


def test_shutdown_saves_the_state_of_a_runner_stuck_in_a_request(eng, data_dir):
    tid = add(eng, start=True, config={"slow_ms": 1500, "slow_from": 4})["id"]
    wait_for(lambda: slow_checks(tid))           # check 3 counted but not saved yet (throttled)
    assert saved_n(data_dir, tid) == 2
    eng.shutdown(timeout=0.2)
    assert saved_n(data_dir, tid) == 3


def test_the_last_of_two_quick_restarts_still_alerts_and_saves_while_the_first_runner_is_stuck(eng, data_dir,
                                                                                                monkeypatch):
    monkeypatch.setattr(engine_mod, "PREV_RUNNER_WAIT_S", 0.3)
    gate = threading.Event()
    first: list = []
    real_check = DummyMonitor.check

    def check(monitor):  # the first runner's 3rd check hangs, like a request that never returns
        first[:] = first or [monitor]
        if monitor is first[0] and monitor.state.get("n", 0) >= 2:
            EVENTS.append((monitor.ctx.task_id, "stuck"))
            gate.wait(10)
        real_check(monitor)

    monkeypatch.setattr(DummyMonitor, "check", check)
    tid = add(eng, start=True, config={"repeat": True})["id"]
    try:
        wait_for(lambda: (tid, "stuck") in EVENTS and saved_n(data_dir, tid) == 2)
        eng.update_task(tid, {"name": "A"})      # R2 waits for the stuck R1 ...
        eng.update_task(tid, {"name": "B"})      # ... and R3 for R2, which gives up on R1 first
        wait_for(lambda: eng.get_task(tid)["alerts"] >= 3)   # R3 alerts (repeat: on every check) ...
        wait_for(lambda: saved_n(data_dir, tid) >= 4)        # ... and saves
        eng.stop_task(tid)
        wait_for(lambda: stopped(eng, tid))
        alerts, n = eng.get_task(tid)["alerts"], saved_n(data_dir, tid)
        assert n == eng.get_task(tid)["checks"]  # R1's 2 checks, then R3's from the state R1 saved
    finally:
        gate.set()                               # R1's request returns at last
    wait_for(lambda: EVENTS.count((tid, "teardown")) == 2)  # R3's, then R1's
    time.sleep(0.1)
    assert eng.get_task(tid)["alerts"] == alerts and saved_n(data_dir, tid) == n   # R1 may do neither


def test_a_state_file_that_cannot_be_deleted_does_not_stop_a_restart_or_a_delete(eng, data_dir, monkeypatch):
    def held_by_antivirus(tid):
        raise PermissionError(13, "The process cannot access the file", str(state_file(data_dir, tid)))

    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.get_task(tid)["alerts"] == 1 and saved_n(data_dir, tid) >= 2)
    real_delete = eng.storage.delete_state
    monkeypatch.setattr(eng.storage, "delete_state", held_by_antivirus)

    eng.update_task(tid, {"config": {"url": "item-2"}})  # new store: the old state is wiped
    wait_for(lambda: eng.get_task(tid)["alerts"] == 1)   # fresh baseline, so it alerts on its 2nd check
    assert [a["title"] for a in eng.list_alerts()] == ["Item item-2", "Item item-1"]
    assert any(m.startswith("Could not delete what this task saw before") for m in task_logs(eng, tid, "warning"))
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    assert saved_n(data_dir, tid) == eng.get_task(tid)["checks"]  # the new store's checks only

    eng.reset_state(tid)                                 # not running: the file stays, but is never loaded
    assert saved_n(data_dir, tid) > 0
    eng.start_task(tid)
    wait_for(lambda: eng.get_task(tid)["alerts"] == 2)   # counted from scratch again
    eng.delete_tasks([tid])
    assert eng.list_tasks() == [] and tid not in eng.runners
    wait_for(lambda: EVENTS.count((tid, "teardown")) == 3)
    monkeypatch.setattr(eng.storage, "delete_state", real_delete)
    eng.shutdown(timeout=1)                              # the antivirus let go: the file goes at quit
    assert not state_file(data_dir, tid).exists()


def test_shutdown_saves_the_state_of_a_stuck_runner_that_a_restart_is_still_waiting_for(eng, data_dir):
    tid = add(eng, start=True, config={"slow_ms": 1500, "slow_from": 4})["id"]
    wait_for(lambda: slow_checks(tid))           # check 3 counted but not saved yet (throttled)
    assert saved_n(data_dir, tid) == 2
    eng.update_task(tid, {"name": "Renamed"})    # the new runner waits for the stuck one
    eng.shutdown(timeout=0.2)
    assert saved_n(data_dir, tid) == 3


def test_shutdown_saves_a_state_the_stuck_monitor_is_still_changing(eng, data_dir, monkeypatch):
    gate = threading.Event()
    real_check = DummyMonitor.check

    def check(monitor):  # the 3rd check keeps filling the state in until the app has quit
        real_check(monitor)
        if monitor.state["n"] == 3:
            seen = monitor.state["seen"] = {str(i): i for i in range(5000)}
            EVENTS.append((monitor.ctx.task_id, "busy"))
            i = 0
            while not gate.is_set():
                key = str(i % 10000)
                if seen.pop(key, None) is None:
                    seen[key] = i
                i += 1

    monkeypatch.setattr(DummyMonitor, "check", check)
    # Python 3.10-3.12 write indented JSON with the pure-Python encoder, which walks
    # each dict step by step; 3.13's C encoder copies them first and hides the problem.
    monkeypatch.setattr(json.encoder, "c_make_encoder", None)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)                  # switch threads often, as a busy PC would
    tid = add(eng, start=True)["id"]
    try:
        wait_for(lambda: (tid, "busy") in EVENTS)
        eng.shutdown(timeout=0.2)
        saved = json.loads(state_file(data_dir, tid).read_text("utf-8"))
    finally:
        gate.set()
        sys.setswitchinterval(interval)
    assert saved["n"] == 3 and saved["seen"]
    assert not [m for m in task_logs(eng, tid) if m.startswith("Could not save monitor state")]


def test_concurrent_starts_never_leave_a_runner_that_ignores_stop(eng, monkeypatch):
    real_start = engine_mod.TaskRunner.start

    def slow_start(runner):  # widen the gap between publishing a runner and starting it
        time.sleep(0.005)
        real_start(runner)

    monkeypatch.setattr(engine_mod.TaskRunner, "start", slow_start)
    ids = [add(eng, f"i{n}")["id"] for n in range(5)]
    for tid in ids:
        barrier = threading.Barrier(2)
        calls = [lambda: eng.start_task(tid), lambda: eng._spawn(tid, restart=True)]
        threads = [threading.Thread(target=lambda c=c: (barrier.wait(), c())) for c in calls]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    eng.bulk("stop", None)
    names = {f"task-{tid}" for tid in ids}
    wait_for(lambda: not [t for t in threading.enumerate() if t.name in names])


def test_bulk_start_and_stop_save_the_task_list_once(eng, monkeypatch):
    ids = [add(eng, f"i{n}")["id"] for n in range(5)]
    saves: list[str] = []
    real_save = eng.storage.save
    monkeypatch.setattr(eng.storage, "save", lambda name, data: (saves.append(name), real_save(name, data)))
    eng.bulk("start", None)
    assert saves.count("tasks") == 1
    eng.bulk("stop", ids + ["t_gone"])
    assert saves.count("tasks") == 2
    assert not any(t["running"] for t in eng.list_tasks())


def test_an_automatic_name_follows_the_new_target_but_a_custom_one_stays(eng):
    tid = add(eng, "item-1")["id"]
    assert eng.get_task(tid)["name"] == "Dummy · item-1"
    # The edit form sends the name back as it was shown.
    assert eng.update_task(tid, {"name": "Dummy · item-1", "config": {"url": "item-2"}})["name"] == "Dummy · item-2"
    assert eng.update_task(tid, {"config": {"url": "item-3"}})["name"] == "Dummy · item-3"
    assert eng.update_task(tid, {"name": "Grails", "config": {"url": "item-3"}})["name"] == "Grails"
    assert eng.update_task(tid, {"name": "Grails", "config": {"url": "item-4"}})["name"] == "Grails"
    assert eng.update_task(tid, {"config": {"url": "item-5"}})["name"] == "Grails"


def test_reset_state_forgets_what_the_task_has_seen(eng, data_dir):
    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.get_task(tid)["alerts"] == 1 and saved_n(data_dir, tid) >= 2)
    view = eng.reset_state(tid)
    assert view["id"] == tid and view["running"]
    wait_for(lambda: eng.get_task(tid)["alerts"] == 2)  # counted from scratch again: alerted on its 2nd check
    assert any(m.startswith("Forgot what this task has seen") for m in task_logs(eng, tid))
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    eng.reset_state(tid)
    assert not state_file(data_dir, tid).exists() and not eng.get_task(tid)["running"]
    with pytest.raises(ApiError) as err:
        eng.reset_state("t_missing")
    assert err.value.status == 404


def test_duplicate_is_inserted_after_the_original(eng, data_dir):
    a, b = add(eng, "a", webhook_url="https://discord.com/api/webhooks/1/x"), add(eng, "b")
    q = eng.bus.subscribe()
    copy = eng.duplicate_task(a["id"])
    assert copy["id"] not in (a["id"], b["id"])
    assert copy["name"] == "Dummy · a (copy)" and copy["config"] == a["config"] and not copy["running"]
    assert copy["webhook_url"] == a["webhook_url"]
    order = [a["id"], copy["id"], b["id"]]
    assert [t["id"] for t in eng.list_tasks()] == order
    assert [t["id"] for t in json.loads((data_dir / "tasks.json").read_text("utf-8"))] == order
    assert q.get_nowait() == ("tasks_reordered", order)
    with pytest.raises(ApiError):
        eng.duplicate_task("t_missing")


def test_start_stop_and_bulk(eng):
    ids = [add(eng, f"i{n}")["id"] for n in range(3)]
    assert eng.bulk("start", None) == {"ok": True, "count": 3}
    wait_for(lambda: all(eng.get_task(t)["checks"] >= 1 for t in ids))
    eng.start_task(ids[0])  # already running: no second runner
    assert eng.bulk("stop", [ids[0], "t_unknown"]) == {"ok": True, "count": 1}
    wait_for(lambda: stopped(eng, ids[0]))
    assert [eng.get_task(t)["running"] for t in ids] == [False, True, True]
    assert eng.bulk("delete", ids[1:]) == {"ok": True, "count": 2}
    assert [t["id"] for t in eng.list_tasks()] == ids[:1]
    with pytest.raises(ApiError, match="Unknown action"):
        eng.bulk("explode", None)
    for fn in (eng.start_task, eng.stop_task, eng.get_task):
        with pytest.raises(ApiError) as err:
            fn("t_missing")
        assert err.value.status == 404
    assert sum(1 for tid, ev in EVENTS if tid == ids[0] and ev == "setup") == 1


def test_bulk_with_an_empty_selection_does_nothing(eng):
    add(eng, "a")
    add(eng, "b")
    assert eng.bulk("delete", []) == {"ok": True, "count": 0}
    assert len(eng.list_tasks()) == 2


def test_delete_stops_the_task_and_removes_its_state(eng, data_dir):
    tid = add(eng, start=True)["id"]
    wait_for(lambda: state_file(data_dir, tid).exists())
    q = eng.bus.subscribe()
    eng.delete_tasks([tid])
    assert eng.list_tasks() == [] and not state_file(data_dir, tid).exists()
    assert ("tasks_removed", [tid]) in [q.get(timeout=1) for _ in range(q.qsize())]
    wait_for(lambda: (tid, "teardown") in EVENTS)
    time.sleep(0.05)
    assert not state_file(data_dir, tid).exists()  # the stopping runner did not write it back
    with pytest.raises(ApiError):
        eng.get_task(tid)


def test_alerts_reach_the_discord_webhook(eng, fake_discord):
    eng.update_settings({"webhook_url": f"{fake_discord.base}/api/webhooks/1/global",
                         "webhook_username": "Bot", "webhook_content": "@here"})
    tid = add(eng, start=True)["id"]
    wait_for(lambda: fake_discord.posts)
    path, payload = fake_discord.posts[0]
    assert path == "/api/webhooks/1/global"
    embed = payload["embeds"][0]
    assert embed["title"] == "Item item-1" and embed["url"] == "https://store.test/item"
    assert embed["author"] == {"name": "Restock · item-1"}
    assert embed["fields"] == [{"name": "Price", "value": "$10", "inline": True}]
    assert embed["footer"] == {"text": f"MonitorApp {__version__} · Dummy · item-1"}
    assert payload["username"] == "Bot" and payload["content"] == "@here"
    assert payload["allowed_mentions"]["parse"]
    assert not [m for m in task_logs(eng, tid) if "No Discord webhook" in m]


def test_task_webhook_and_alert_content_override_the_global_ones(eng, fake_discord):
    eng.update_settings({"webhook_url": f"{fake_discord.base}/api/webhooks/1/global", "webhook_content": "@here"})
    add(eng, "a", start=True, webhook_url=f"{fake_discord.base}/api/webhooks/2/own",
        config={"content": "<@&123>"})
    wait_for(lambda: fake_discord.posts)
    path, payload = fake_discord.posts[0]
    assert path == "/api/webhooks/2/own" and payload["content"] == "<@&123>"


def drain(q: queue.Queue) -> list[tuple[str, object]]:
    events = []
    while True:
        try:
            events.append(q.get_nowait())
        except queue.Empty:
            return events


def test_each_alert_shows_whether_it_reached_discord(eng, fake_discord):
    q = eng.bus.subscribe()
    fake_discord.status, fake_discord.body = 404, b'{"message": "Unknown Webhook", "code": 10015}'
    eng.update_settings({"webhook_url": f"{fake_discord.base}/api/webhooks/1/deleted"})
    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.get_task(tid)["discord_failures"] == 1)
    [alert] = eng.list_alerts()
    assert (alert["discord"], alert["discord_error"]) == ("failed", "HTTP 404: Unknown Webhook")
    view = eng.get_task(tid)
    assert view["alerts"] == 1 and view["errors"] == 0  # errors still counts failed checks only
    assert "Could not send “Item item-1” to Discord: HTTP 404: Unknown Webhook" in task_logs(eng, tid, "error")
    health = eng.get_discord_health()
    assert health["ok"] is False and health["error"] == "HTTP 404: Unknown Webhook" and health["ts"]
    events = drain(q)
    names = [name for name, _ in events]
    assert names.index("alert") < names.index("alert_updated")
    assert ("alert_updated", {"id": alert["id"], "discord": "failed",
                              "discord_error": "HTTP 404: Unknown Webhook"}) in events
    assert ("discord_health", health) in events

    fake_discord.status, fake_discord.body = 204, b""
    eng.update_settings({"webhook_url": f"{fake_discord.base}/api/webhooks/2/new"})
    assert eng.get_discord_health() == {"ok": None, "error": "", "ts": None}  # a new webhook: not tried yet
    other = add(eng, "item-2", start=True)["id"]
    wait_for(lambda: eng.get_discord_health()["ok"] is True)
    assert (eng.list_alerts()[0]["discord"], eng.list_alerts()[0]["discord_error"]) == ("sent", "")
    assert eng.get_task(other)["discord_failures"] == 0


def test_alerts_without_a_webhook_are_marked_off(eng):
    add(eng, start=True)
    wait_for(lambda: eng.list_alerts())
    assert (eng.list_alerts()[0]["discord"], eng.list_alerts()[0]["discord_error"]) == ("off", "")


def test_a_passing_webhook_test_marks_discord_healthy(eng, fake_discord):
    url = f"{fake_discord.base}/api/webhooks/1/abc"
    eng.test_webhook({"url": url})
    assert eng.get_discord_health()["ok"] is None  # not the saved webhook
    eng.update_settings({"webhook_url": url})
    eng.test_webhook({})
    assert eng.get_discord_health()["ok"] is True


def test_alerts_still_unsent_at_quit_are_sent_on_the_next_start(make_engine, data_dir, fake_discord):
    eng = make_engine()
    eng.notifier.RETRY_BASE_S = 60.0
    fake_discord.status = 503
    eng.update_settings({"webhook_url": f"{fake_discord.base}/api/webhooks/1/x"})
    tid = add(eng, start=True)["id"]
    wait_for(lambda: eng.list_alerts() and eng.list_alerts()[0]["discord"] == "retrying")
    assert any("retrying for up to an hour" in m for m in task_logs(eng, tid, "warning"))
    eng.shutdown(discord_timeout=0.3)
    outbox = json.loads((data_dir / "outbox.json").read_text("utf-8"))
    alert_id = eng.list_alerts()[0]["id"]
    assert [d["meta"] for d in outbox] == [{"alert_id": alert_id, "task_id": tid}]
    assert json.loads((data_dir / "alerts.json").read_text("utf-8"))[0]["discord"] == "retrying"
    too_old = {**outbox[0], "created": outbox[0]["created"] - 2 * 3_600_000, "meta": {"alert_id": 999}}
    (data_dir / "outbox.json").write_text(json.dumps(outbox + [too_old]), "utf-8")

    fake_discord.status = 204
    posts = len(fake_discord.posts)
    eng2 = make_engine()
    eng2.start()
    wait_for(lambda: eng2.list_alerts()[0]["discord"] == "sent")
    time.sleep(0.1)
    assert len(fake_discord.posts) == posts + 1 and not (data_dir / "outbox.json").exists()
    assert "Sending 1 Discord alert(s) left over from last time" in task_logs(eng2)
    assert eng2.bus.alert({"title": "new"})["id"] > alert_id  # ids never repeat after a restart


def test_alerts_left_queued_by_a_crash_are_marked_as_not_sent(make_engine, data_dir):
    data_dir.mkdir(parents=True)
    (data_dir / "alerts.json").write_text(json.dumps([
        {"id": 5, "title": "A", "discord": "queued", "discord_error": ""},
        {"id": 6, "title": "B", "discord": "sent", "discord_error": ""},
        {"id": 7, "title": "C"}]), "utf-8")
    eng = make_engine()
    eng.start()
    assert [(a["title"], a["discord"]) for a in eng.list_alerts()] == [("C", "off"), ("B", "sent"), ("A", "failed")]
    assert "1 Discord alert(s) from last time were never sent (MonitorApp was closed first)" in task_logs(eng)


def test_no_webhook_warning_is_logged_once_per_task(eng):
    tid = add(eng, start=True, config={"repeat": True})["id"]
    wait_for(lambda: len(eng.list_alerts()) >= 4)
    warnings = [m for m in task_logs(eng, tid, "warning") if "No Discord webhook set" in m]
    assert len(warnings) == 1
    assert task_logs(eng, tid, "alert")[:2] == ["Restock: Item item-1"] * 2


@pytest.mark.parametrize("fail, level, message", [
    ("monitor", "warning", "store is password protected · retrying in 0s"),
    ("http", "warning", "HTTP 503 from store.test/x · retrying in 0s"),
    ("value", "error", "ValueError: bad data (check:"),
])
def test_failed_checks_back_off_log_and_recover(eng, fast_backoff, fail, level, message):
    tid = add(eng, start=True, config={"fail": fail, "fail_times": 2})["id"]
    wait_for(lambda: len(eng.list_alerts()) == 1)
    logs = task_logs(eng, tid)
    failures = [m for m in task_logs(eng, tid, level) if message in m]
    assert len(failures) == 1, logs  # the same error twice in a row is logged once
    assert "Recovered after 2 failed check(s)" in logs
    view = eng.get_task(tid)
    assert view["errors"] == 2 and view["status"] == "running" and view["running"]
    assert view["last_error"] and view["last_error_at"]


def test_repeated_errors_mark_the_task_and_do_not_flood_the_log(eng, fast_backoff):
    tid = add(eng, start=True, config={"fail": "http", "fail_times": 10 ** 6})["id"]
    wait_for(lambda: eng.get_task(tid)["errors"] >= 12)
    view = eng.get_task(tid)
    assert view["status"] == "error" and view["last_error"] == "HTTP 503 from store.test/x"
    assert view["running"]  # it keeps trying
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    errors = eng.get_task(tid)["errors"]
    lines = [(e["level"], e["msg"]) for e in eng.bus.logs if e["task_id"] == tid and "HTTP 503" in e["msg"]]
    assert len(lines) == 2 + errors // 10  # failures 1 and 3, then every 10th
    assert [level for level, _ in lines] == ["warning"] + ["error"] * (len(lines) - 1)


def test_rate_limit_without_proxies_waits_at_least_30s(eng, fast_backoff):
    tid = add(eng, start=True, config={"fail": "ratelimit", "fail_times": 1})["id"]
    wait_for(lambda: task_logs(eng, tid, "warning"))
    assert task_logs(eng, tid, "warning") == [
        "HTTP 429 (rate limited) from store.test/x, retry after 3s · waiting 30s"]
    assert eng.get_task(tid)["checks"] == 0
    start = time.monotonic()
    eng.stop_task(tid)
    wait_for(lambda: stopped(eng, tid))
    assert time.monotonic() - start < 2  # stopping cuts the wait short


@pytest.fixture
def failure_waits(monkeypatch) -> list[str]:
    """Records every failure message (with its wait) and makes the waits themselves near-instant."""
    msgs: list[str] = []
    real_report = engine_mod.TaskRunner._report_failure

    def report(self, exc, msg, *args):
        msgs.append(msg)
        real_report(self, exc, msg, *args)

    monkeypatch.setattr(engine_mod.TaskRunner, "_report_failure", report)
    monkeypatch.setattr(engine_mod, "random", SimpleNamespace(uniform=lambda a, b: 0.0001))
    return msgs


def test_repeated_rate_limits_without_proxies_wait_longer_each_time(eng, failure_waits):
    tid = add(eng, start=True, config={"fail": "ratelimit", "fail_times": 4})["id"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= 1)
    waits = [m.rsplit("· waiting ", 1)[1] for m in failure_waits]
    assert waits == ["30s", "60s", "120s", "120s"]


def test_a_rate_limit_after_a_network_error_still_waits_30s(eng, failure_waits):
    tid = add(eng, start=True, config={"fail": "network_then_ratelimit", "fail_times": 2})["id"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= 1)
    assert failure_waits[0] == "connection reset · retrying in 2s"
    assert failure_waits[1] == "HTTP 429 (rate limited) from store.test/x, retry after 3s · waiting 30s"


def test_rate_limit_with_proxies_rotates_instead_of_waiting(eng, fast_backoff):
    plist = eng.save_proxy_list({"name": "Resi", "proxies": "10.0.0.1:80\n10.0.0.2:80"})
    tid = add(eng, start=True, proxy_list_id=plist["id"], config={"fail": "ratelimit", "fail_times": 1})["id"]
    wait_for(lambda: task_logs(eng, tid, "warning"))
    assert task_logs(eng, tid, "warning")[0].endswith("· rotating proxy")
    assert [m for m in task_logs(eng, tid) if m.startswith("Starting · ")][0].endswith("· 2 proxies · every 0.02s")


def test_failing_setup_is_retried_instead_of_killing_the_task(eng, fast_backoff):
    tid = add(eng, start=True, config={"fail": "setup"})["id"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= 2)
    assert "store is down · retrying in 0s" in task_logs(eng, tid, "warning")
    assert [ev for t, ev in EVENTS if t == tid] == ["setup", "setup"]
    assert eng.get_task(tid)["running"]
    eng.stop_task(tid)
    wait_for(lambda: (tid, "teardown") in EVENTS)


def test_proxy_lists(eng, data_dir):
    view = eng.save_proxy_list({"name": " Resi US ", "proxies": "# main\n1.1.1.1:80\n2.2.2.2:81:u:p\n1.1.1.1:80"})
    pid = view["id"]
    assert pid.startswith("p_") and view["name"] == "Resi US"
    assert view["proxies"] == ["1.1.1.1:80", "2.2.2.2:81:u:p"] and view["count"] == 2 and view["used_by"] == 0
    with pytest.raises(ApiError, match=r"Line 2: bad port") as err:
        eng.save_proxy_list({"name": "x", "proxies": "1.1.1.1:80\nhost:99999"})
    assert err.value.status == 400
    with pytest.raises(ApiError, match="Paste at least one proxy"):
        eng.save_proxy_list({"name": "empty", "proxies": "# nothing\n"})
    assert eng.save_proxy_list({"proxies": "3.3.3.3:80"})["name"] == "Proxy list 2"

    tid = add(eng, proxy_list_id=pid)["id"]
    assert eng.get_task(tid)["proxy_list_name"] == "Resi US" and eng.get_task(tid)["proxy_count"] == 2
    updated = eng.save_proxy_list({"name": "", "proxies": "4.4.4.4:80"}, pid)
    assert updated["name"] == "Resi US" and updated["proxies"] == ["4.4.4.4:80"] and updated["used_by"] == 1
    with pytest.raises(ApiError) as err:
        eng.save_proxy_list({"proxies": "4.4.4.4:80"}, "p_missing")
    assert err.value.status == 404

    eng.delete_proxy_list(pid)
    assert [p["name"] for p in eng.list_proxy_lists()] == ["Proxy list 2"]
    assert eng.get_task(tid)["proxy_list_id"] is None
    assert json.loads((data_dir / "tasks.json").read_text("utf-8"))[0]["proxy_list_id"] is None
    assert [p["name"] for p in json.loads((data_dir / "proxies.json").read_text("utf-8"))] == ["Proxy list 2"]
    with pytest.raises(ApiError) as err:
        eng.delete_proxy_list(pid)
    assert err.value.status == 404


@BACKENDS
def test_testing_proxies_reports_a_refused_redirect_as_that_proxys_result(eng, prefer, monkeypatch):
    # Pretend "localhost" is this computer: a proxy that redirects there gets an HttpError.
    monkeypatch.setattr(http_mod, "_is_loopback_host", lambda host: host == "localhost")
    eng.update_settings({"http_client": prefer})
    with serve(lambda h: (204, {}, b"")) as good, \
            serve(lambda h: (302, {"Location": "http://localhost:9/api/settings"}, b"")) as bad:
        out = eng.test_proxies({"proxies": f"{good[7:]}\n{bad[7:]}", "url": "http://shop.invalid/"})
    assert (out["ok"], out["total"]) == (1, 2)
    assert [(r["ok"], r["status"]) for r in out["results"]] == [(True, 204), (False, 302)]
    assert out["results"][1]["error"].startswith("Refused a redirect from shop.invalid/ to this computer")


def test_testing_proxies_reports_an_unexpected_error_as_that_proxys_result(eng, monkeypatch):
    def broken(self, url, **kw):
        raise ValueError("bad header")

    monkeypatch.setattr(http_mod.HttpClient, "get", broken)
    out = eng.test_proxies({"proxies": "10.0.0.1:80", "url": "http://shop.invalid/"})
    assert out["results"] == [{"proxy": "10.0.0.1:80", "ok": False, "status": 0, "ms": None,
                               "error": "Test failed: ValueError: bad header"}]


def test_changing_a_proxy_list_restarts_the_tasks_using_it(eng):
    pid = eng.save_proxy_list({"name": "A", "proxies": "1.1.1.1:80"})["id"]
    tid = add(eng, start=True, proxy_list_id=pid)["id"]
    other = add(eng, "other", start=True)["id"]
    wait_for(lambda: eng.get_task(tid)["checks"] >= 1)
    eng.save_proxy_list({"proxies": "1.1.1.1:80\n2.2.2.2:80"}, pid)
    wait_for(lambda: [ev for t, ev in EVENTS if t == tid].count("setup") == 2)
    assert "Restarted 1 running task(s): proxy list updated" in task_logs(eng)
    eng.delete_proxy_list(pid)
    wait_for(lambda: [ev for t, ev in EVENTS if t == tid].count("setup") == 3)
    assert [ev for t, ev in EVENTS if t == other].count("setup") == 1


def test_settings_are_validated_and_clamped(eng, data_dir):
    q = eng.bus.subscribe()
    new = eng.update_settings({
        "default_delay_ms": 10, "request_timeout_s": 999, "http_client": "bogus", "impersonate": "opera",
        "theme": "neon", "sound": 1, "resume_on_launch": 0, "webhook_username": "  Bot  ",
        "webhook_url": "  https://discord.com/api/webhooks/1/abc  ", "unknown_key": "x"})
    assert new == {**DEFAULT_SETTINGS, "default_delay_ms": 250, "request_timeout_s": 120, "sound": True,
                   "resume_on_launch": False, "webhook_username": "Bot",
                   "webhook_url": "https://discord.com/api/webhooks/1/abc"}
    assert json.loads((data_dir / "settings.json").read_text("utf-8")) == new
    assert ("settings", new) in [q.get(timeout=1) for _ in range(q.qsize())]
    assert eng.update_settings({"default_delay_ms": "abc", "request_timeout_s": float("nan")})["default_delay_ms"] \
        == DEFAULT_SETTINGS["default_delay_ms"]
    assert eng.update_settings({"default_delay_ms": 10 ** 12})["default_delay_ms"] == MAX_DELAY_MS
    before = eng.get_settings()
    assert eng.update_settings({"theme": "light", "http_client": "urllib", "impersonate": "safari"}) \
        == {**before, "theme": "light", "http_client": "urllib", "impersonate": "safari"}
    with pytest.raises(ApiError, match="should start with https://discord.com"):
        eng.update_settings({"webhook_url": "discord.com/api/webhooks/1/abc", "theme": "dark"})
    assert eng.get_settings()["theme"] == "light"  # a rejected update changes nothing
    with pytest.raises(ApiError):
        eng.update_settings(["theme", "dark"])


@pytest.mark.parametrize("value", ["false", "true", "", "0", 2, -1, 0.0, None, [], {}])
def test_a_switch_setting_takes_only_true_or_false(eng, value):
    """bool("false") is True: a string must not turn a switch on (or off)."""
    before = eng.get_settings()
    with pytest.raises(ApiError, match="Alert sound must be true or false") as err:
        eng.update_settings({"sound": value, "theme": "dark"})
    assert err.value.status == 400
    assert eng.get_settings() == before  # nothing changed, not even the theme
    with pytest.raises(ApiError, match="Check for updates automatically must be true or false"):
        eng.update_settings({"update_check": value})
    assert eng.get_settings() == before


def test_switch_settings_over_http(server):
    eng, port = server
    status, _, body = call(port, "PUT", "/api/settings", {"sound": "false"}, MUTATE)
    assert (status, json.loads(body)) == (400, {"error": "Alert sound must be true or false"})
    assert eng.get_settings()["sound"] is False
    for value in (True, False, 1, 0):
        status, _, body = call(port, "PUT", "/api/settings", {"sound": value}, MUTATE)
        assert status == 200 and json.loads(body)["sound"] is bool(value)
    assert eng.get_settings()["sound"] is False


def test_everything_persists_across_restarts(make_engine, data_dir):
    eng = make_engine()
    pid = eng.save_proxy_list({"name": "Resi", "proxies": "1.1.1.1:80"})["id"]
    a = add(eng, "a", proxy_list_id=pid, start=True)["id"]
    b = add(eng, "b")["id"]
    wait_for(lambda: len(eng.list_alerts()) == 1)
    eng.update_settings({"theme": "dark"})
    eng.shutdown()
    assert not [r for r in eng.runners.values() if r.is_alive()]

    eng2 = make_engine()
    assert [t["id"] for t in eng2.list_tasks()] == [a, b]
    assert [eng2.get_task(t)["running"] for t in (a, b)] == [True, False]
    assert eng2.get_task(a)["status"] == "idle"  # not started until start()
    assert [(p["id"], p["name"], p["used_by"]) for p in eng2.list_proxy_lists()] == [(pid, "Resi", 1)]
    assert [x["title"] for x in eng2.list_alerts()] == ["Item a"]
    assert eng2.get_settings()["theme"] == "dark"
    eng2.start()
    wait_for(lambda: eng2.get_task(a)["checks"] >= 2)
    assert "Resumed 1 task(s) from last session" in task_logs(eng2)
    assert len(eng2.list_alerts()) == 1  # the saved state means no new baseline/alert
    assert b not in eng2.runners

    eng2.update_settings({"resume_on_launch": False})
    eng2.shutdown()
    eng3 = make_engine()
    eng3.start()
    time.sleep(0.1)
    assert eng3.runners == {} and not eng3.get_task(a)["running"]
    assert not json.loads((data_dir / "tasks.json").read_text("utf-8"))[0]["running"]


def test_test_webhook(eng, fake_discord):
    url = f"{fake_discord.base}/api/webhooks/1/abc"
    assert eng.test_webhook({"url": url}) == {
        "ok": True, "message": "Sent", "warning": "This doesn't look like a Discord webhook URL."}
    embed = fake_discord.posts[0][1]["embeds"][0]
    assert embed["title"] == "MonitorApp is connected ✅"
    assert "Dummy" in embed["fields"][0]["value"] and "Website" in embed["fields"][0]["value"]
    fake_discord.status, fake_discord.body = 404, b'{"message": "Unknown Webhook", "code": 10015}'
    eng.update_settings({"webhook_url": url})
    assert eng.test_webhook({}) == {"ok": False, "message": "HTTP 404: Unknown Webhook",
                                    "warning": "This doesn't look like a Discord webhook URL."}
    eng.update_settings({"webhook_url": ""})
    with pytest.raises(ApiError, match="Paste your Discord webhook URL first"):
        eng.test_webhook({})


def test_a_corrupt_data_file_is_kept_aside_not_lost(data_dir, make_engine):
    data_dir.mkdir(parents=True)
    (data_dir / "tasks.json.corrupt-20250101-000000").write_text("an older copy", "utf-8")
    (data_dir / "tasks.json").write_text('[{"id": "t_1", "type": ', "utf-8")
    (data_dir / "settings.json").write_text('"not an object"', "utf-8")
    (data_dir / "proxies.json").write_bytes(b"")  # e.g. after a power cut
    eng = make_engine()
    assert eng.list_tasks() == [] and eng.get_settings() == DEFAULT_SETTINGS
    [backup] = [p for p in data_dir.glob("tasks.json.corrupt-*") if "20250101" not in p.name]
    assert backup.read_text("utf-8") == '[{"id": "t_1", "type": '
    assert (data_dir / "tasks.json.corrupt-20250101-000000").read_text("utf-8") == "an older copy"
    assert len(list(data_dir.glob("proxies.json.corrupt-*"))) == 1
    eng.start()
    warnings = task_logs(eng, level="warning")
    assert any(m.startswith(f"tasks.json could not be read and was moved to {backup.name}") for m in warnings)
    assert any(m.startswith("proxies.json could not be read") for m in warnings)


def test_files_saved_with_a_byte_order_mark_are_read(data_dir, make_engine):
    data_dir.mkdir(parents=True)
    hook = "https://discord.com/api/webhooks/1/abc"
    (data_dir / "settings.json").write_text(json.dumps({"webhook_url": hook, "theme": "light"}), "utf-8-sig")
    eng = make_engine()
    assert eng.get_settings()["webhook_url"] == hook and eng.get_settings()["theme"] == "light"
    assert not list(data_dir.glob("*.corrupt*"))


def test_a_data_file_held_by_another_program_is_not_reset(data_dir, monkeypatch):
    # Antivirus / OneDrive holding tasks.json must not make the app start empty and
    # then overwrite the user's tasks.
    data_dir.mkdir(parents=True)
    saved = '[{"id": "t_1", "type": "dummy_test", "name": "Mine", "config": {"url": "a"}}]'
    (data_dir / "tasks.json").write_text(saved, "utf-8")
    def locked_open(path, *args, **kwargs):
        if str(path).endswith("tasks.json"):
            raise PermissionError(13, "The process cannot access the file because it is being used")
        return open(path, *args, **kwargs)

    sleeps: list[float] = []
    monkeypatch.setattr(util_mod, "open", locked_open, raising=False)
    monkeypatch.setattr(util_mod, "time", SimpleNamespace(sleep=sleeps.append, strftime=time.strftime,
                                                          time=time.time))
    with pytest.raises(PermissionError):
        Engine(Storage(data_dir))
    monkeypatch.undo()
    assert len(sleeps) == 5  # retried for a moment first
    assert (data_dir / "tasks.json").read_text("utf-8") == saved and not list(data_dir.glob("*.corrupt*"))


def test_state_files_only_accept_safe_task_ids(tmp_path):
    storage = Storage(tmp_path)
    for bad in ("../settings", "a/b", "a\\b", "", "x" * 65):
        with pytest.raises(ValueError):
            storage.save_state(bad, {})
    storage.save_state("t_ok", {"seen": [1, 2]})
    assert storage.load_state("t_ok") == {"seen": [1, 2]}
    storage.delete_state("t_ok")
    storage.delete_state("t_ok")  # already gone: fine
    assert storage.load_state("t_ok") == {}


def test_shutdown_joins_the_runners(eng, data_dir):
    ids = [add(eng, f"i{n}", start=True)["id"] for n in range(3)]
    wait_for(lambda: all(eng.get_task(t)["checks"] >= 1 for t in ids))
    runners = list(eng.runners.values())
    eng.shutdown(timeout=3)
    assert not any(r.is_alive() for r in runners)
    assert sorted(t for t, ev in EVENTS if ev == "teardown") == sorted(ids)
    assert all(state_file(data_dir, t).exists() for t in ids)
    assert all(t["running"] for t in json.loads((data_dir / "tasks.json").read_text("utf-8")))  # resume later
    eng.start_task(ids[0])  # no new runners once closing
    assert not any(r.is_alive() for r in eng.runners.values())


# =====================================================================================
# plugins
# =====================================================================================
def test_plugins_are_loaded_but_the_template_is_not():
    types = load_plugins()
    assert {"page", "shopify", "rockstar"} <= set(types)
    assert "example" not in types


@pytest.fixture
def template():
    module = importlib.import_module("monitorapp.monitors._template")
    register(module.ExampleMonitor)
    yield module.ExampleMonitor
    monitors_base._REGISTRY.pop("example", None)


def test_the_template_works_once_copied(template):
    product = {"title": "Hoodie", "available": False, "price": "$60", "image": "https://img.test/h.png"}
    with serve(lambda h: json_response(product)) as base:
        cfg = template.validate({"url": f"{base[7:]}/api/products/1"})
        assert cfg == {"url": f"https://{base[7:]}/api/products/1", "alert_sold_out": False}
        cfg["url"] = f"{base}/api/products/1"
        ctx, cap = make_ctx(cfg)
        monitor = template(ctx)
        assert template.target_label(cfg) == base[7:]
        monitor.check()
        assert cap.alerts == [] and cap.status == "Out of stock" and monitor.state == {"available": False}
        product["available"] = True
        monitor.check()
        monitor.check()
        assert cap.kinds() == ["restock"]
        assert (cap.alerts[0].title, cap.alerts[0].price, cap.alerts[0].store) == ("Hoodie", "$60", base[7:])
        product["available"] = False
        monitor.check()                       # sold-out alerts are off by default
        assert cap.kinds() == ["restock"]
        product.clear()
        with pytest.raises(MonitorError, match="expected JSON"):
            monitor.check()


# =====================================================================================
# local server
# =====================================================================================
@pytest.fixture
def server(eng):
    srv = make_server(App(eng), port=closed_port())
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    port = srv.server_address[1]
    yield eng, port
    srv.closing = True
    srv.shutdown()
    srv.server_close()


MUTATE = {"X-MonitorApp": "1", "Content-Type": "application/json"}


def call(port: int, method: str, path: str, body=None, headers: dict | None = None, app_header: bool = True):
    """One request on its own connection: (status, lower-cased headers, body bytes).
    Sends ``X-MonitorApp: 1`` like the UI does, unless ``app_header`` is False."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        base = {"Connection": "close", **({"X-MonitorApp": "1"} if app_header else {})}
        conn.request(method, path, body=data, headers={**base, **(headers or {})})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def test_bootstrap(server):
    eng, port = server
    add(eng, "a")
    status, headers, body = call(port, "GET", "/api/bootstrap")
    assert status == 200 and headers["content-type"] == "application/json; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    data = json.loads(body)
    assert set(data) == {"app", "version", "meta", "settings", "discord_health", "tasks", "proxy_lists",
                         "alerts", "logs", "remote", "update", "client"}
    assert data["client"] == {"remote": False, "device": None}  # the PC's own dashboard
    assert data["remote"]["enabled"] is False and data["remote"]["listening"] is False
    assert (data["app"], data["version"]) == (APP_NAME, __version__)
    types = [t["type"] for t in data["meta"]["monitor_types"]]
    assert {"page", "shopify", "rockstar", "dummy_test"} <= set(types)
    orders = [t["order"] for t in data["meta"]["monitor_types"]]
    assert orders == sorted(orders)
    assert data["meta"]["http_backends"] == {"curl_cffi": HAVE_CURL_CFFI, "urllib": True}
    assert data["meta"]["in_venv"] == (sys.prefix != sys.base_prefix)
    assert data["meta"]["install_curl_cffi"].endswith(" -m pip install curl_cffi")
    assert data["settings"] == DEFAULT_SETTINGS
    assert data["discord_health"] == {"ok": None, "error": "", "ts": None}
    assert [t["target"] for t in data["tasks"]] == ["a"]
    assert data["proxy_lists"] == [] and data["alerts"] == []
    assert data["logs"][-1]["msg"] == "Added task “Dummy · a”"


def test_api_round_trip(server):
    eng, port = server
    status, _, body = call(port, "POST", "/api/tasks", {"type": "dummy_test", "config": {"url": "a\nb"}}, MUTATE)
    assert status == 200
    tid = json.loads(body)[0]["id"]
    assert len(json.loads(body)) == 2
    status, _, body = call(port, "PUT", f"/api/tasks/{tid}", {"name": "Mine"}, MUTATE)
    assert status == 200 and json.loads(body)["name"] == "Mine"
    assert call(port, "GET", f"/api/tasks/{tid}")[0] == 200
    assert json.loads(call(port, "DELETE", f"/api/tasks/{tid}", None, MUTATE)[2]) == {"ok": True}
    status, _, body = call(port, "GET", f"/api/tasks/{tid}")
    assert status == 404 and json.loads(body) == {"error": "Task not found"}
    status, _, body = call(port, "POST", "/api/tasks", {"type": "dummy_test", "config": {}}, MUTATE)
    assert status == 400 and json.loads(body) == {"error": "Item is required"}
    status, _, body = call(port, "POST", "/api/tasks/bulk", {"action": "delete"}, MUTATE)
    assert (status, json.loads(body)) == (200, {"ok": True, "count": 1})


def test_mutations_need_the_app_header(server):
    eng, port = server
    status, _, body = call(port, "POST", "/api/tasks", {"type": "dummy_test", "config": {"url": "a"}},
                           {"Content-Type": "application/json"}, app_header=False)
    assert status == 403 and json.loads(body) == {"error": "Missing X-MonitorApp header"}
    assert call(port, "DELETE", "/api/alerts", app_header=False)[0] == 403
    assert call(port, "POST", "/api/tasks", {"type": "dummy_test", "config": {"url": "a"}},
                {"Content-Type": "application/json", "X-MonitorApp": "yes"}, app_header=False)[0] == 403
    assert eng.list_tasks() == []


@pytest.mark.parametrize("path", ["/api/settings", "/api/proxies", "/api/tasks", "/api/bootstrap", "/api/alerts",
                                  "/api/logs", "/api/meta", "/api/nope"])
def test_reads_need_the_app_header_too(server, path):
    # A monitored page that redirects to the app's own API must not get the webhook URL
    # or proxy passwords back (monitors never send this header).
    eng, port = server
    eng.update_settings({"webhook_url": "https://discord.com/api/webhooks/1/SECRET"})
    status, _, body = call(port, "GET", path, app_header=False)
    assert status == 403 and json.loads(body) == {"error": "Missing X-MonitorApp header"}
    assert b"SECRET" not in body
    status, _, body = call(port, "GET", "/api/ping", app_header=False)
    assert status == 200 and json.loads(body)["app"] == APP_NAME


@pytest.mark.parametrize("site, allowed", [(None, True), ("same-origin", True), ("cross-site", False),
                                           ("same-site", False), ("none", False)])
def test_the_event_stream_refuses_other_sites(server, site, allowed):
    _, port = server
    extra = f"Sec-Fetch-Site: {site}\r\n" if site else ""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{extra}\r\n".encode())
        status_line = sock.makefile("rb").readline()
    assert status_line.startswith(b"HTTP/1.1 200" if allowed else b"HTTP/1.1 403")


def test_head_on_the_event_stream_answers_at_once_with_no_body(server):
    """HEAD /api/events must not start the stream (it would never end and hold a thread)."""
    _, port = server
    with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
        sock.sendall(f"HEAD /api/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                     f"Sec-Fetch-Site: same-origin\r\nConnection: close\r\n\r\n".encode())
        received = b""
        try:
            while chunk := sock.recv(4096):
                received += chunk
        except socket.timeout:
            pytest.fail(f"HEAD /api/events was still open after 3 s: {received[:200]!r}")
    head, _, body = received.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 405") and body == b""
    assert b"text/event-stream" not in head


@pytest.mark.parametrize("host", ["evil.test", "evil.test:{port}", "127.0.0.1", "localhost:1", ""])
def test_unknown_host_headers_are_refused(server, host):
    eng, port = server
    for path in ("/", "/api/bootstrap"):
        status, _, body = call(port, "GET", path, headers={"Host": host.format(port=port)})
        assert status == 403 and body == b"Forbidden host"
    assert call(port, "GET", "/api/ping", headers={"Host": f"localhost:{port}"})[0] == 200


def test_cross_origin_requests_are_refused(server):
    eng, port = server
    for origin in ("http://evil.test", f"http://evil.test:{port}", "null"):
        status, _, body = call(port, "PUT", "/api/settings", {"theme": "dark"}, {**MUTATE, "Origin": origin})
        assert status == 403 and json.loads(body) == {"error": "Cross-origin request refused"}
    assert eng.get_settings()["theme"] == "system"
    status, _, _ = call(port, "PUT", "/api/settings", {"theme": "dark"},
                        {**MUTATE, "Origin": f"http://127.0.0.1:{port}"})
    assert status == 200 and eng.get_settings()["theme"] == "dark"


def test_preflight_is_never_approved(server):
    _, port = server
    status, headers, _ = call(port, "OPTIONS", "/api/settings",
                              headers={"Origin": "http://evil.test", "Access-Control-Request-Method": "PUT"})
    assert status == 403 and "access-control-allow-origin" not in headers


def test_bad_bodies(server):
    eng, port = server
    status, _, body = call(port, "PUT", "/api/settings", b"theme=dark",
                           {"X-MonitorApp": "1", "Content-Type": "application/x-www-form-urlencoded"})
    assert status == 415 and json.loads(body) == {"error": "Expected application/json"}
    status, _, body = call(port, "PUT", "/api/settings", b"{theme: dark", MUTATE)
    assert status == 400 and json.loads(body) == {"error": "Invalid JSON"}
    status, _, body = call(port, "PUT", "/api/settings", b"\xff\xfe", MUTATE)
    assert status == 400
    status, _, body = call(port, "POST", "/api/tasks", b"[]", MUTATE)
    assert status == 400 and json.loads(body) == {"error": "Expected a JSON object"}
    assert eng.get_settings()["theme"] == "system"


def test_bulk_with_a_non_object_body_is_a_400(server):
    _, port = server
    status, _, body = call(port, "POST", "/api/tasks/bulk", b'["delete"]', MUTATE)
    assert status == 400 and "Internal error" not in json.loads(body)["error"]


@pytest.mark.parametrize("path", ["/../monitorapp/engine.py", "/../engine.py", "/css/../../engine.py",
                                  "/%2e%2e/engine.py", "/%2e%2e/%2e%2e/monitorapp/engine.py", "/..%2fengine.py",
                                  "/js/../../../README.md", "//etc/passwd", "/..\\engine.py"])
def test_files_outside_the_web_folder_are_not_served(server, path):
    _, port = server
    status, _, body = call(port, "GET", path)
    assert b"class Engine" not in body and b"root:" not in body and b"# MonitorApp" not in body
    if status == 200:  # unknown non-file paths get the app shell
        assert body.lstrip().lower().startswith(b"<!doctype html")
    else:
        assert status == 404


WINDOWS_PATH_TRICKS = ["/\\\\evil-share\\s\\x.js", "/\\\\evil-share\\s\\x", "/\\\\?\\UNC\\evil-share\\s\\x.js",
                       "//\\evil-share\\s\\x.js", "/C:/evil-share/x.js", "/C:\\evil-share\\x.js", "/evil-share:x.js",
                       "/js/..\\..\\evil-share.py", "/js/evil-share.js::$DATA", "/.evil-share.js", "/js//evil-share.js"]


def assert_never_touched(request) -> tuple[int, bytes]:
    """Make ``request()`` while recording every file the process looks at: nothing named
    after the request (a share, a drive, a stream) may be touched (security review: on
    Windows, resolving WEB_DIR / "\\\\host\\share\\x" connects to that share)."""
    touched: list[str] = []

    def spy(fn):
        def inner(path, *args, **kwargs):
            touched.append(str(path))
            return fn(path, *args, **kwargs)
        return inner

    with pytest.MonkeyPatch.context() as mp:
        for name in ("stat", "lstat", "scandir", "open", "readlink"):
            mp.setattr(os, name, spy(getattr(os, name)))
        status, _, body = request()
    assert not [p for p in touched if "evil-share" in p]
    return status, body


@pytest.mark.parametrize("path", WINDOWS_PATH_TRICKS)
def test_ui_file_paths_are_looked_up_never_built_from_the_request(server, path):
    _, port = server
    status, body = assert_never_touched(lambda: call(port, "GET", path))
    assert (status, body) == (404, b"Not found")
    for ok in ("/", "/index.html", "/js/app.js", "/js/vendor/qrcodegen.js", "/icons/icon-192.png", "/manifest.json",
               "/pair", "/tasks"):
        assert call(port, "GET", ok)[0] == 200, ok


def test_unknown_api_paths_and_wrong_methods(server):
    _, port = server
    status, headers, body = call(port, "GET", "/api/nope")
    assert status == 404 and json.loads(body) == {"error": "Not found"}
    assert headers["content-type"].startswith("application/json")
    status, _, body = call(port, "GET", "/api/shutdown")
    assert status == 405 and json.loads(body) == {"error": "Method not allowed"}
    status, _, body = call(port, "DELETE", "/api/settings", None, MUTATE)
    assert status == 405 and json.loads(body) == {"error": "Method not allowed"}
    assert call(port, "POST", "/index.html", None, MUTATE)[0] == 405


def test_the_ui_is_served_with_a_content_security_policy(server):
    _, port = server
    for path in ("/", "/index.html", "/tasks"):
        status, headers, body = call(port, "GET", path)
        assert status == 200 and headers["content-type"] == "text/html; charset=utf-8"
        csp = headers["content-security-policy"]
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert headers["x-content-type-options"] == "nosniff"
    status, headers, _ = call(port, "GET", "/js/app.js")
    assert status == 200 and headers["content-type"] == "text/javascript; charset=utf-8"
    assert "content-security-policy" not in headers
    assert call(port, "GET", "/js/missing.js")[0] == 404


def test_events_stream_hello_then_logs(server):
    eng, port = server
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        stream = sock.makefile("rb")
        assert stream.readline().startswith(b"HTTP/1.1 200")
        headers = {}
        while (line := stream.readline().strip()):
            key, _, value = line.decode().partition(":")
            headers[key.lower()] = value.strip()
        assert headers["content-type"] == "text/event-stream; charset=utf-8"

        def next_event() -> tuple[str, str]:
            event = data = ""
            while True:
                line = stream.readline().decode().rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data = line[6:]
                elif line == "" and event:
                    return event, data

        assert next_event() == ("hello", "{}")
        entry = eng.bus.log("info", "ping from the test")
        while (event := next_event())[0] != "log" or "ping from the test" not in event[1]:
            pass
        assert json.loads(event[1]) == entry


def open_events(port: int):
    """Connect to the event stream; returns (socket, next_event function)."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    stream = sock.makefile("rb")
    while stream.readline().strip():  # status line and headers
        pass

    def next_event() -> tuple[str, str]:
        event = data = ""
        while True:
            raw = stream.readline()
            if not raw:
                raise AssertionError("the server closed the event stream")
            line = raw.decode().rstrip("\n")
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
            elif line == "" and event:
                return event, data

    return sock, next_event


def test_lone_surrogates_never_break_the_api_or_the_event_stream(server):
    eng, port = server
    tid = add(eng, "a")["id"]
    sock, next_event = open_events(port)
    with sock:
        eng._set_runtime(tid, status_text="Watching 3 products on Test Store \ud83d")
        eng.bus.log("info", "half an emoji: \ud83d", task_id=tid)
        eng.bus.log("info", "still streaming")
        events = [next_event() for _ in range(3)]
        assert [e for e, _ in events][-2:] == ["log", "log"]
        assert json.loads(events[-2][1])["msg"] == "half an emoji: \ud83d"
    for path in ("/api/bootstrap", "/api/tasks", "/api/logs"):
        status, _, body = call(port, "GET", path)
        assert status == 200 and json.loads(body)
    status, _, body = call(port, "PUT", f"/api/tasks/{tid}", b'{"name": "x \\ud83d"}', MUTATE)
    assert status == 200 and json.loads(body)["name"] == "x \ufffd"


def test_reset_state_route(server):
    eng, port = server
    tid = add(eng, "a")["id"]
    status, _, body = call(port, "POST", f"/api/tasks/{tid}/reset-state", None, MUTATE)
    assert status == 200 and json.loads(body)["id"] == tid
    assert call(port, "POST", "/api/tasks/t_missing/reset-state", None, MUTATE)[0] == 404


def test_reset_connections_do_not_print_tracebacks(server, capfd):
    _, port = server
    for _ in range(3):  # what a browser does when it cancels a load
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(f"GET /api/ping HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        sock.recv(65536)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
    time.sleep(0.3)
    assert call(port, "GET", "/api/ping")[0] == 200
    assert "Exception occurred during processing" not in capfd.readouterr().err


@pytest.mark.parametrize("outer_path", ["/api/settings", "/"])
def test_a_refused_request_cannot_smuggle_another_one(server, outer_path):
    eng, port = server
    inner_body = json.dumps({"theme": "light"}).encode()
    inner = (f"PUT /api/settings HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-MonitorApp: 1\r\n"
             f"Content-Type: application/json\r\nContent-Length: {len(inner_body)}\r\n\r\n").encode() + inner_body
    outer = (f"POST {outer_path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://evil.test\r\n"
             f"Content-Type: text/plain\r\nContent-Length: {len(inner)}\r\n\r\n").encode() + inner
    received = b""
    with socket.create_connection(("127.0.0.1", port), timeout=0.5) as sock:
        sock.sendall(outer)
        try:
            while chunk := sock.recv(65536):
                received += chunk
        except (socket.timeout, ConnectionResetError):
            pass
    assert received.count(b"HTTP/1.1 ") == 1 and received.startswith((b"HTTP/1.1 403", b"HTTP/1.1 405"))
    assert eng.get_settings()["theme"] == "system"


# =====================================================================================
# app
# =====================================================================================
def test_a_second_launch_on_the_same_data_folder_opens_the_running_one(tmp_path, dummy, monkeypatch):
    engines: list[Engine] = []
    opened: list[tuple] = []
    monkeypatch.setattr(app_mod, "Engine", lambda *a: engines.append(Engine(*a)) or engines[-1])
    monkeypatch.setattr(app_mod, "open_app_window", lambda url, data_dir, theme=None: opened.append((url, theme)))
    data, port, other_port = tmp_path / "data", closed_port(), closed_port()
    results: dict[str, int] = {}

    def launch(name: str, *args: str) -> threading.Thread:
        thread = threading.Thread(target=lambda: results.setdefault(name, app_mod.main(
            [*args, "--data-dir", str(data)])))
        thread.start()
        return thread

    first = launch("first", "--no-window", "--port", str(port))
    try:
        wait_for(lambda: (data / "instance.json").exists(), timeout=10)
        # Started on another port (e.g. the usual one is taken): still finds the running copy.
        second = launch("second", "--port", str(other_port))
        second.join(15)
        if second.is_alive():  # it started a second copy: stop it, then fail
            call(other_port, "POST", "/api/shutdown", None, MUTATE)
            second.join(10)
        assert results.get("second") == 0 and len(engines) == 1
        assert opened == [(f"http://127.0.0.1:{port}/", "system")]  # with the running copy's theme
    finally:
        call(port, "POST", "/api/shutdown", None, MUTATE)
        first.join(10)
    assert results["first"] == 0 and not (data / "instance.json").exists()


def test_the_app_window_title_bar_gets_the_theme_colour(tmp_path, monkeypatch):
    web = Path(app_mod.__file__).parent / "web"
    css, theme_js = (web / "css" / "base.css").read_text("utf-8"), (web / "js" / "theme.js").read_text("utf-8")
    for name, color in app_mod.WINDOW_COLORS.items():  # the same colours as the page background
        assert f"--bg: {color};" in css.split(f':root[data-theme="{name}"]')[1].split("}")[0]
        assert f"{name}: '{color}'" in theme_js
    dark, light = "--install-autogenerated-theme=11,13,18", "--install-autogenerated-theme=246,247,249"
    monkeypatch.setattr(app_mod, "_system_theme", lambda: "light")
    assert app_mod._window_theme_args("dark") == [dark, "--force-dark-mode"]
    assert app_mod._window_theme_args("light") == [light]
    assert app_mod._window_theme_args("system") == app_mod._window_theme_args(None) == [light]
    monkeypatch.setattr(app_mod, "_system_theme", lambda: "dark")
    assert app_mod._window_theme_args("system") == [dark]  # the page follows the system by itself
    monkeypatch.setattr(app_mod, "_system_theme", lambda: None)
    assert app_mod._window_theme_args("system") == [] and app_mod._window_theme_args("dark")[0] == dark

    started: list[list[str]] = []
    monkeypatch.setattr(app_mod, "_find_chromium", lambda: "browser")
    monkeypatch.setattr(app_mod.subprocess, "Popen", lambda args, **kw: started.append(args))
    app_mod.open_app_window("http://127.0.0.1:1/", tmp_path, "dark")
    assert started[0][:2] == ["browser", "--app=http://127.0.0.1:1/"] and started[0][-2:] == [dark, "--force-dark-mode"]
