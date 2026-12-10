"""Website monitor: form validation, visible-text extraction, and alerts that fire once
per transition, all against a page served on 127.0.0.1."""

from __future__ import annotations

import time
from contextlib import contextmanager

import pytest

from monitorapp.http import HAVE_CURL_CFFI, HttpError, RateLimited
from monitorapp.monitors import MonitorError, load_plugins
from monitorapp.monitors.page import EXCERPT_LIMIT, PageMonitor, parse_page, visible_lines
from tests.helpers import make_ctx, serve

PRODUCT_PATH = "/products/blue-hoodie"


class Site:
    """A page whose HTML (and status) the test changes between checks. Setting
    ``redirect`` sends the page's visitors elsewhere on the site, where ``pages`` (or a
    plain page) answers."""

    def __init__(self, html: str) -> None:
        self.html = html
        self.status = 200
        self.headers: dict = {}
        self.url = ""
        self.redirect: str | None = None
        self.pages: dict[str, str] = {}

    def route(self, handler):
        path = handler.path.split("?", 1)[0]
        if path == PRODUCT_PATH and self.redirect:
            return 302, {"Location": self.redirect}, b""
        body = self.pages.get(path, "<p>Somewhere else</p>") if path != PRODUCT_PATH else self.html
        return self.status, {"Content-Type": "text/html; charset=utf-8", **self.headers}, body.encode()


@contextmanager
def site(html: str = "<p>Hello</p>"):
    s = Site(html)
    with serve(s.route) as base:
        s.url = f"{base}{PRODUCT_PATH}"
        yield s


def start(url: str, state: dict | None = None, *, prefer: str = "urllib", **config):
    cfg = PageMonitor.validate({"url": url, **config})
    ctx, cap = make_ctx(cfg, state, prefer=prefer)
    return PageMonitor(ctx), cap


def page(body: str, title: str = "Blue Hoodie", head: str = "") -> str:
    return f"<!DOCTYPE html><html><head><title>{title}</title>{head}</head><body>{body}</body></html>"


IN_STOCK = page('<h1>Blue Hoodie</h1><button type="submit" name="add">Add to cart</button>')
SOLD_OUT = page('<h1>Blue Hoodie</h1><button type="submit" disabled>Sold out</button>')


# --- metadata & form -------------------------------------------------------------------
def test_registered_with_the_specified_metadata():
    assert load_plugins()["page"] is PageMonitor
    meta = PageMonitor.meta()
    assert (meta["type"], meta["name"], meta["color"], meta["icon"], meta["order"]) == \
        ("page", "Website", "#38BDF8", "globe", 90)
    assert (meta["default_delay_ms"], meta["min_delay_ms"]) == (60_000, 5_000)
    fields = {f["key"]: f for f in meta["fields"]}
    assert list(fields) == ["url", "mode", "text", "case_sensitive"]
    assert fields["url"]["kind"] == "url" and fields["url"]["required"] and fields["url"]["multi"]
    assert fields["mode"]["kind"] == "select" and fields["mode"]["default"] == "appears"
    assert fields["mode"]["options"] == [{"value": "appears", "label": "Text appears"},
                                         {"value": "disappears", "label": "Text disappears"},
                                         {"value": "changes", "label": "Page changes"}]
    assert not fields["text"]["required"]  # required unless "Page changes": checked in validate()
    assert fields["case_sensitive"]["kind"] == "toggle"
    assert fields["case_sensitive"]["default"] is False and fields["case_sensitive"]["advanced"]


def test_validate_normalises_input():
    cfg = PageMonitor.validate({"url": "  Example.com/Products/X?variant=1#reviews ", "text": "  Add   to\ncart "})
    assert cfg == {"url": "https://example.com/Products/X?variant=1", "mode": "appears",
                   "text": "Add to cart", "case_sensitive": False}


def test_validate_requires_text_unless_watching_for_changes():
    for mode in ("appears", "disappears"):
        with pytest.raises(ValueError, match="Text to look for is required"):
            PageMonitor.validate({"url": "example.com", "mode": mode, "text": "   "})
    assert PageMonitor.validate({"url": "example.com", "mode": "changes"})["mode"] == "changes"


def test_validate_falls_back_to_appears_for_an_unknown_mode():
    assert PageMonitor.validate({"url": "example.com", "mode": "bogus", "text": "x"})["mode"] == "appears"


@pytest.mark.parametrize("typed", ["", "   "])
def test_validate_requires_a_url(typed):
    with pytest.raises(ValueError, match="Page URL is required"):
        PageMonitor.validate({"url": typed, "text": "x"})


@pytest.mark.parametrize("typed", ["not a url", "example", "ftp://example.com/a", "https://exa mple.com",
                                   "example.com:99999", "example.com:0"])
def test_validate_rejects_things_that_are_not_web_pages(typed):
    with pytest.raises(ValueError, match="doesn't look like a web page address") as err:
        PageMonitor.validate({"url": typed, "text": "x"})
    assert typed in str(err.value)


@pytest.mark.parametrize("url, label", [
    ("https://www.example.com/", "example.com"),
    ("https://shop.example.com/products/blue-hoodie/?variant=1", "shop.example.com/products/blue-hoodie"),
    ("http://127.0.0.1:8080/p", "127.0.0.1:8080/p"),
])
def test_target_label_is_host_and_path(url, label):
    assert PageMonitor.target_label({"url": url}) == label


def test_target_label_shortens_long_paths():
    label = PageMonitor.target_label({"url": "https://example.com/collections/" + "a" * 100})
    assert len(label) <= 48 and label.startswith("example.com/collections/") and label.endswith("…")
    assert PageMonitor.default_task_name({"url": "https://example.com/x"}) == "Website · example.com/x"


# --- reading pages ---------------------------------------------------------------------------
def test_visible_text_skips_markup_scripts_styles_and_comments():
    html = page(
        '<!-- Add to cart --><script nonce="abc">var label = "<p>Add to cart</p>";</script>'
        '<style>.add-to-cart::after { content: "Add to cart" }</style><noscript>Add to cart</noscript>'
        '<template><p>Add to cart</p></template><svg><text>Add to cart</text></svg>'
        '<div data-label="Add to cart" x-show="qty > 0">Only&nbsp;<b>3</b>   left &amp; shipping</div>'
        '<p>Under < $50 <i>today</i></p><ul><li>One</li><li>Two</li></ul>',
        head='<meta name="description" content="Add to cart">')
    assert visible_lines(html) == ["Only 3 left & shipping", "Under < $50 today", "One", "Two"]


def test_parse_page_reads_title_and_share_image():
    html = page("<p>x</p>", title="\n  Blue &amp; White   Hoodie\n",
                head='<meta property="og:image" content="/img/hoodie.jpg?v=1&amp;w=600">')
    parsed = parse_page(html, "https://shop.example.com/products/blue-hoodie")
    assert parsed.title == "Blue & White Hoodie"
    assert parsed.image == "https://shop.example.com/img/hoodie.jpg?v=1&w=600"
    assert parse_page("<p>x</p>", "https://example.com/").title == ""


def test_broken_markup_is_read_like_a_browser_would():
    assert visible_lines('<p title="a > b">Shown</p><div x-show=\'n > 0\'>Too</div>') == ["Shown", "Too"]
    # An element that is never closed doesn't hide the rest of the page.
    assert visible_lines("<p>Before</p><script>never closed<p>After</p>") == ["Before", "never closed", "After"]
    assert visible_lines("<p>Before</p><!-- never closed <p>After</p>") == ["Before", "After"]
    # A tag that never ends takes the rest of the page with it.
    assert visible_lines("<p>Before</p><a href='x") == ["Before"]
    assert visible_lines('<p>One</p><a title="unclosed>Two</a><p>Three</p>') == ["One", "Two", "Three"]
    parsed = parse_page('<head><script>var t = "<title>Not it</title>";</script><title>A<!-- x -->B</title>'
                        '<script>"<meta property=og:image content=/not-it.jpg>"</script>'
                        '<meta content="/it.jpg" data-x property="og:image"></head>', "https://example.com/p")
    assert (parsed.title, parsed.image) == ("A B", "https://example.com/it.jpg")


N = 40_000  # about 300 KB each: the old regexes needed from 10 seconds to minutes for each of these


@pytest.mark.parametrize("hostile", [
    "<script>" * N, "<!--" * N, "<![CDATA[" * N, "<meta " * N, "<a x" * N, "<title>" * N, "<head>" * N,
    '<p "' * (N + 1) + ">", "<meta " + "a" * 300_000 + ">", ("<meta " + "a" * 4000 + ">") * 75,
    "<meta " + " a" * 150_000 + ">", "<meta content=" + "'" * 100_001 + ">",
], ids=lambda h: repr(h[:12]))
def test_hostile_pages_are_read_in_linear_time(hostile):
    """A check holds Python's GIL while it parses: a slow parse would freeze the whole app."""
    started = time.perf_counter()
    parse_page(hostile, "https://example.com/")
    assert time.perf_counter() - started < 1.0


# --- text appears --------------------------------------------------------------------------
def test_appears_fires_once_per_transition():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, text="add to cart")
        monitor.check()                       # first check: baseline only
        assert cap.alerts == []
        assert cap.status == "“add to cart” is not on the page"
        assert "First check" in cap.logs[-1][1]

        s.html = IN_STOCK
        monitor.check()
        monitor.check()                       # still there: no second alert
        assert cap.kinds() == ["available"]
        alert = cap.alerts[0]
        assert alert.title == "Blue Hoodie"
        assert alert.url == s.url
        assert alert.store == PageMonitor.target_label(monitor.config)
        assert "is now on the page" in alert.description
        assert "Add to cart" in alert.fields[0]["value"]
        assert cap.status == "“add to cart” is on the page"

        s.html = SOLD_OUT
        monitor.check()                       # gone again: re-arms, no alert
        assert len(cap.alerts) == 1
        s.html = IN_STOCK
        monitor.check()
        assert cap.kinds() == ["available", "available"]
        assert monitor.state == {"found": True, "landed_on": ["127.0.0.1", PRODUCT_PATH]}
        assert cap.dirty >= 4


def test_appears_is_silent_when_the_text_is_already_there():
    with site(IN_STOCK) as s:
        monitor, cap = start(s.url, text="Add to cart")
        monitor.check()
        monitor.check()
        assert cap.alerts == []
        assert monitor.state["found"] is True


def test_state_survives_a_restart_without_re_alerting():
    with site(SOLD_OUT) as s:
        state: dict = {}
        first, _ = start(s.url, state, text="Add to cart")
        first.check()
        s.html = IN_STOCK
        first.check()
        second, cap = start(s.url, state, text="Add to cart")  # app restarted, same saved state
        second.check()
        assert cap.alerts == []


def test_text_matches_across_tags_entities_and_line_breaks():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, text="Add to cart")
        monitor.check()
        s.html = page("<button><span>Add</span>&nbsp;to\n   <em>cart</em></button>")
        monitor.check()
        assert cap.kinds() == ["available"]


def test_text_only_in_markup_or_scripts_does_not_count():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, text="Add to cart")
        monitor.check()
        s.html = page('<button data-label="Add to cart">Sold out</button>',
                      head='<script>window.labels = {atc: "Add to cart"}</script>')
        monitor.check()
        assert cap.alerts == []


def test_case_insensitive_by_default():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, text="add to cart")
        monitor.check()
        s.html = page("<button>ADD TO CART</button>")
        monitor.check()
        assert cap.kinds() == ["available"]


def test_case_sensitive_when_ticked():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, text="Add to cart", case_sensitive=True)
        monitor.check()
        s.html = page("<button>ADD TO CART</button>")
        monitor.check()
        assert cap.alerts == []
        s.html = page("<button>Add to cart</button>")
        monitor.check()
        assert cap.kinds() == ["available"]


def test_title_falls_back_to_the_host():
    with site("<p>Sold out</p>") as s:
        monitor, cap = start(s.url, text="In stock")
        monitor.check()
        s.html = "<p>In stock</p>"
        monitor.check()
        assert cap.alerts[0].title == s.url.split("/")[2]


# --- text disappears ---------------------------------------------------------------------------
def test_disappears_fires_once_per_transition():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, mode="disappears", text="Sold out")
        monitor.check()
        assert cap.alerts == []
        s.html = IN_STOCK
        monitor.check()
        monitor.check()
        assert cap.kinds() == ["available"]   # "Sold out" going away is good news
        assert "is no longer on the page" in cap.alerts[0].description
        s.html = SOLD_OUT
        monitor.check()                       # back: re-arms, no alert
        s.html = IN_STOCK
        monitor.check()
        assert cap.kinds() == ["available", "available"]


@pytest.mark.parametrize("mode, text, kind", [
    ("appears", "Add to cart", "available"), ("disappears", "Sold out", "available"),
    ("disappears", "Notify me when available", "available"), ("disappears", "Add to cart", "sold_out"),
    ("appears", "Out of stock", "sold_out"),
])
def test_the_alert_says_whether_it_can_be_bought(mode, text, kind):
    with site(page("<p>Nothing yet</p>")) as s:
        monitor, cap = start(s.url, mode=mode, text=text)
        s.html = page("<p>Nothing yet</p>") if mode == "appears" else page(f"<p>{text}</p>")
        monitor.check()
        s.html = page(f"<p>{text}</p>") if mode == "appears" else page("<p>Nothing yet</p>")
        monitor.check()
        assert cap.kinds() == [kind]


# --- pages that are not the page ---------------------------------------------------------------
@pytest.mark.parametrize("where", ["/password", "/throttle/queue", "/challenge"])
def test_password_queue_and_bot_check_pages_are_not_read_as_the_page(where):
    with site(SOLD_OUT) as s:
        s.pages[where] = page("<p>Opening soon</p>", title="Queue")
        monitor, cap = start(s.url, mode="disappears", text="Sold out")
        monitor.check()
        saved = dict(monitor.state)
        s.redirect = where
        with pytest.raises(MonitorError, match="password, queue or bot-check page"):
            monitor.check()
        assert monitor.state == saved
        s.redirect = None
        monitor.check()
        assert cap.alerts == []


def test_text_appearing_is_not_re_alerted_after_every_queue_blip():
    with site(SOLD_OUT) as s:
        s.pages["/password"] = page("<p>Enter store password</p>", title="Store - Opening Soon")
        monitor, cap = start(s.url, text="Add to cart")
        monitor.check()
        s.html = IN_STOCK
        for _ in range(3):
            monitor.check()
            s.redirect = "/password"
            with pytest.raises(MonitorError):
                monitor.check()
            s.redirect = None
        assert cap.kinds() == ["available"]


def test_a_bot_check_served_as_the_page_is_skipped():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, mode="disappears", text="Sold out")
        monitor.check()
        s.html = page("<p>Checking your browser before accessing the site.</p>", title="Just a moment...")
        with pytest.raises(MonitorError, match=r"showed a bot check \(“Just a moment\.\.\.”\)"):
            monitor.check()
        assert cap.alerts == [] and monitor.state["found"] is True


def test_the_usual_redirect_is_followed_but_a_new_one_is_not():
    with site(SOLD_OUT) as s:
        s.redirect = "/en-us/products/blue-hoodie"     # e.g. the store's country version
        s.pages[s.redirect] = SOLD_OUT
        monitor, cap = start(s.url, mode="disappears", text="Sold out")
        monitor.check()
        assert monitor.state["landed_on"] == ["127.0.0.1", "/en-us/products/blue-hoodie"]
        s.pages[s.redirect] = IN_STOCK
        monitor.check()
        assert cap.kinds() == ["available"]
        s.redirect = "/"
        with pytest.raises(MonitorError, match=r"redirected to 127.0.0.1/ instead of the usual page"):
            monitor.check()
        s.redirect = None   # the page itself, without the redirect, is always fine
        monitor.check()
        assert cap.kinds() == ["available"]


# --- page changes ----------------------------------------------------------------------------
def churn(n: int, body: str) -> str:
    """The same visible page with per-request tokens, tracking ids and inline data."""
    return page(f'{body}<input type="hidden" name="csrf" value="tok{n}"><script nonce="n{n}">'
                f'window.t = {n};</script><style>.x{n} {{}}</style><!-- rendered in {n} ms -->',
                head=f'<meta name="csrf-token" content="c{n}"><script src="/app.js?v={n}"></script>')


def test_changes_ignores_script_and_token_churn():
    with site(churn(1, "<p>Price: $50</p>")) as s:
        monitor, cap = start(s.url, mode="changes")
        monitor.check()
        assert "First check" in cap.logs[-1][1]
        for n in range(2, 6):
            s.html = churn(n, "<p>Price: $50</p>")
            monitor.check()
        assert cap.alerts == []
        assert cap.status == "Watching 1 line of text"


def test_changes_reports_what_changed():
    with site(churn(1, "<h1>Hoodie</h1><p>Price: $50</p><p>Sizes: S M</p>")) as s:
        monitor, cap = start(s.url, mode="changes")
        monitor.check()
        s.html = churn(2, "<h1>Hoodie</h1><p>Price: $45</p><p>Sizes: S M</p><p>*New* colour_way</p>")
        monitor.check()
        monitor.check()
        assert cap.kinds() == ["info"]
        alert = cap.alerts[0]
        assert alert.title == "Blue Hoodie" and alert.description == "The page's text changed."
        fields = {f["name"]: f["value"] for f in alert.fields}
        assert fields["Removed"] == "Price: $50"
        assert fields["Added"] == "Price: $45\n\\*New\\* colour\\_way"  # shown literally in Discord


def test_changes_excerpt_stays_short():
    old = "".join(f"<p>Old line {i} {'x' * 150}</p>" for i in range(40))
    new = "".join(f"<p>New line {i} {'y' * 150}</p>" for i in range(40))
    with site(page(old)) as s:
        monitor, cap = start(s.url, mode="changes")
        monitor.check()
        s.html = page(new)
        monitor.check()
        alert = cap.alerts[0]
        excerpt = "\n".join(f["value"] for f in alert.fields)
        assert 0 < len(excerpt) <= EXCERPT_LIMIT <= 900
        assert "more changed lines not shown" in alert.description


# --- errors -------------------------------------------------------------------------------
def test_http_errors_are_raised_for_the_engine():
    with site(IN_STOCK) as s:
        monitor, cap = start(s.url, text="Add to cart")
        s.status = 404
        with pytest.raises(HttpError):
            monitor.check()
        s.status, s.headers = 429, {"Retry-After": "12"}
        with pytest.raises(RateLimited) as err:
            monitor.check()
        assert err.value.retry_after == 12
        assert monitor.state == {}


def test_warns_once_about_a_page_without_text():
    with site("<html><body><div id='root'></div><script>render()</script></body></html>") as s:
        monitor, cap = start(s.url, mode="changes")
        monitor.check()
        monitor.check()
        warnings = [msg for level, msg in cap.logs if level == "warning"]
        assert len(warnings) == 1 and "JavaScript" in warnings[0]


@pytest.mark.skipif(not HAVE_CURL_CFFI, reason="curl_cffi is not installed")
def test_works_through_curl_cffi():
    with site(SOLD_OUT) as s:
        monitor, cap = start(s.url, prefer="curl_cffi", text="Add to cart")
        assert monitor.http.backend == "curl_cffi"
        monitor.check()
        s.html = IN_STOCK
        monitor.check()
        assert cap.kinds() == ["available"]
