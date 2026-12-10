"""Any web page: alert when some text appears on it, disappears from it, or when
the page's text changes. Handy for stores MonitorApp has no dedicated type for.

Pages are compared on the text a visitor would read, not the raw HTML, so scripts,
styles, tracking ids and per-request tokens that change on every load do not
trigger alerts. Text that a page only fills in later with JavaScript can't be seen.
"""

from __future__ import annotations

import difflib
import hashlib
import html
import re
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from ..util import host_of, normalize_url, truncate
from .base import Alert, BaseMonitor, Field, MonitorError, register

MODES = ("appears", "disappears", "changes")

LABEL_LIMIT = 48           # target label in the Tasks table
CONTEXT_CHARS = 70         # text shown either side of a match
EXCERPT_LIMIT = 900        # total size of the "what changed" excerpt
EXCERPT_LINES = 8          # changed lines shown in one alert
EXCERPT_LINE_LIMIT = 160   # one changed line in the excerpt
SAVED_TEXT_LIMIT = 100_000  # page text kept in the saved state to describe the next change

# Watched text that means "you can't buy it": it disappearing is good news, it appearing bad news.
_UNAVAILABLE_RE = re.compile(r"sold\s*out|out\s*of\s*stock|unavailable|notify\s*me|coming\s*soon|wait\s*list",
                             re.I)
# Where stores send visitors instead of the page during a drop: password page, waiting room, bot check.
_INTERSTITIAL_PATHS = ("/password", "/challenge", "/checkpoint", "/queue")
_BOT_CHECK_TITLE_RE = re.compile(r"^(?:just a moment|attention required|checking your browser|one more step"
                                 r"|verifying you are human|pardon our interruption|robot or human)", re.I)

# Markup is read in one forward pass (str.find and short anchored regexes), never with
# patterns like "<script>.*?</script>" that rescan to the end of the page from every "<":
# a page with thousands of unclosed tags would take minutes and, as Python's re holds the
# GIL, freeze every other task, the Discord queue and the dashboard meanwhile.
_HIDDEN_TAGS = frozenset("head script style noscript template svg iframe object".split())  # never shown
_HEAD_SKIPPED = frozenset({"script", "style"})
_BLOCK_TAGS = ("p div li ul ol dl dt dd h1 h2 h3 h4 h5 h6 tr td th table thead tbody tfoot caption section article "
               "header footer main nav aside form fieldset legend figure figcaption blockquote pre address details "
               "summary button option label select textarea").split()
# Tags that start a new line on screen; any other tag is removed without a gap.
_BREAK_TAGS = frozenset(["br", "hr", *_BLOCK_TAGS, *(f"/{name}" for name in _BLOCK_TAGS)])
# Like a browser, "<" only starts markup before a letter, "/", "!" or "?": "under < $50" is text.
_MARKUP_START_RE = re.compile(r"<(?:!--|!\[CDATA\[|/?[a-zA-Z]|[!?])")
_COMMENT_ENDS = {"<!--": "-->", "<![CDATA[": "]]>"}
_TAG_NAME_RE = re.compile(r"<(/?)([a-zA-Z]\w*)")
_QUOTE_OR_GT_RE = re.compile(r"""[>"']""")
_CLOSERS = {name: re.compile(rf"</{name}\s*>", re.I) for name in _HIDDEN_TAGS}
# The value is optional so that a name with no "=" after it is taken in one go: a required
# "=" would make a long run of letters backtrack quadratically.
_ATTR_RE = re.compile(r"""([\w:-]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?""")
_IMAGE_META = ("og:image", "og:image:secure_url", "twitter:image")
_MD_SPECIAL_RE = re.compile(r"([\\*_~`|\[\]()])")


@dataclass
class Page:
    title: str
    lines: list[str]  # visible text, one line per block on screen
    image: str

    @property
    def text(self) -> str:
        """All visible text on one line, for searching."""
        return " ".join(self.lines)


def _tag_end(markup: str, start: int, last_quote: dict[str, int]) -> int:
    """Index just after the ">" that closes the tag at ``markup[start]``, or -1 if the tag
    runs to the end of the page. Quoted values may contain ">" (e.g. x-show="count > 0")."""
    pos = start + 1
    while True:
        m = _QUOTE_OR_GT_RE.search(markup, pos)
        if m is None:
            return -1
        char = m.group()
        if char == ">":
            return m.end()
        if m.start() >= last_quote[char]:  # a quote never closed: the tag ends at the next ">"
            gt = markup.find(">", m.end())
            return -1 if gt < 0 else gt + 1
        pos = markup.find(char, m.end()) + 1


def _tokens(markup: str, skip: frozenset[str]) -> Iterator[tuple[str, str, str]]:
    """Read a page in one forward pass, as ``(kind, name, text)`` pieces: ``("text", "", text)``,
    ``("tag", "div" or "/div", raw tag)``, and ``("skipped", name, "")`` for an element in
    ``skip``, jumped over whole. Every search either moves forward or is done once per page,
    so the time grows linearly with the page's size however broken its markup is."""
    last_quote = {'"': markup.rfind('"'), "'": markup.rfind("'")}
    unclosed: set[str] = set()  # comment kinds and elements with no closer left in the page
    pos = 0
    while (m := _MARKUP_START_RE.search(markup, pos)) is not None:
        start, opener = m.start(), m.group()
        if start > pos:
            yield "text", "", markup[pos:start]
        comment_end = _COMMENT_ENDS.get(opener)
        if comment_end and opener not in unclosed:
            end = markup.find(comment_end, m.end())
            if end >= 0:
                yield "text", "", " "
                pos = end + len(comment_end)
                continue
            unclosed.add(opener)
        if opener[1] in "!?":  # <!DOCTYPE>, <?xml ?> or a comment that is never closed: up to the next ">"
            gt = markup.find(">", start)
            if gt < 0:
                return  # like a browser, the rest of the page is part of the unfinished tag
            pos = gt + 1
            continue
        end = _tag_end(markup, start, last_quote)
        if end < 0:
            return
        slash, name = _TAG_NAME_RE.match(markup, start).groups()
        name = name.lower()
        pos = end
        if not slash and name in skip and name not in unclosed:
            close = _CLOSERS[name].search(markup, end)
            if close is not None:
                yield "skipped", name, ""
                pos = close.end()
                continue
            unclosed.add(name)  # no closer after here, so none after a later opener either
        yield "tag", slash + name, markup[start:end]
    yield "text", "", markup[pos:]


def visible_lines(markup: str) -> list[str]:
    """The text a visitor would read, as lines with whitespace collapsed."""
    pieces = []
    for kind, name, text in _tokens(markup, _HIDDEN_TAGS):
        if kind == "text":
            pieces.append(text)
        elif kind == "skipped" or name in _BREAK_TAGS:
            pieces.append("\n")
    lines = (" ".join(line.split()) for line in html.unescape("".join(pieces)).splitlines())
    return [line for line in lines if line]


def parse_page(markup: str, base_url: str) -> Page:
    title: str | None = None
    title_parts: list[str] | None = None  # set while inside <title>
    image = ""
    # <title> and the share image live in <head>, which visible_lines skips: read them separately.
    for kind, name, text in _tokens(markup, _HEAD_SKIPPED):
        if title_parts is not None:
            if kind == "text":
                title_parts.append(text)
            elif name == "/title":
                title, title_parts = "".join(title_parts), None
        elif name == "title" and title is None:
            title_parts = []
        elif name == "meta" and not image:
            image = _share_image(text, base_url)
        if title is not None and image:
            break
    title = " ".join(html.unescape(title or "").split())
    return Page(title=title, lines=visible_lines(markup), image=image)


def _share_image(tag: str, base_url: str) -> str:
    """The page's preview picture (``og:image``) if this ``<meta>`` tag holds it."""
    attrs = {k.lower(): v.strip("\"'") for k, v in _ATTR_RE.findall(tag) if v}
    kind = (attrs.get("property") or attrs.get("name") or "").lower()
    if kind in _IMAGE_META and attrs.get("content"):
        url = urljoin(base_url, html.unescape(attrs["content"]).strip())
        if url.startswith(("http://", "https://")):
            return url
    return ""


def normalize_page_url(raw: str) -> str:
    typed = (raw or "").strip()
    problem = f"“{typed}” doesn't look like a web page address. Paste a link like https://example.com/product"
    try:
        url = normalize_url(typed)
        parts = urlsplit(url)
        host_ok = "." in (parts.hostname or "") or parts.hostname == "localhost"
        port_ok = parts.port != 0  # .port raises ValueError for a port like :99999
    except ValueError:
        raise ValueError(problem) from None
    if not (host_ok and port_ok):
        raise ValueError(problem)
    return url


def _escape_md(text: str) -> str:
    """Show page text as-is in Discord (and the Activity view) instead of as formatting."""
    text = _MD_SPECIAL_RE.sub(r"\\\1", text)
    return "\\" + text if text[:1] in ("-", "#", ">") else text


def change_excerpt(old: list[str], new: list[str]) -> tuple[list[str], list[str], int]:
    """Lines (removed, added) between two versions of a page, kept short enough for
    one alert, plus how many changed lines were left out."""
    changes: list[tuple[str, str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if op != "equal":
            changes += [("removed", line) for line in old[i1:i2]]
            changes += [("added", line) for line in new[j1:j2]]
    removed: list[str] = []
    added: list[str] = []
    used = 0
    for shown, (side, line) in enumerate(changes):
        piece = _escape_md(truncate(line, EXCERPT_LINE_LIMIT))
        if shown >= EXCERPT_LINES or used + len(piece) + 1 > EXCERPT_LIMIT:
            return removed, added, len(changes) - shown
        (removed if side == "removed" else added).append(piece)
        used += len(piece) + 1
    return removed, added, 0


def _alert_kind(mode: str, needle: str) -> str:
    """"Add to cart" appearing or "Sold out" disappearing means it can be bought; the
    opposite means it sold out."""
    if mode == "changes":
        return "info"
    bad_news = (mode == "appears") == bool(_UNAVAILABLE_RE.search(needle))
    return "sold_out" if bad_news else "available"


def _where(url: str) -> list[str]:
    """What tells two pages apart: the host (without "www.") and the path (without a final "/")."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return [host[4:] if host.startswith("www.") else host, parts.path.rstrip("/")]


def _saved_lines(lines: list[str]) -> list[str]:
    """The first lines of the page, up to SAVED_TEXT_LIMIT characters."""
    kept: list[str] = []
    size = 0
    for line in lines:
        size += len(line) + 1
        if size > SAVED_TEXT_LIMIT:
            break
        kept.append(line)
    return kept


@register
class PageMonitor(BaseMonitor):
    type_id = "page"
    name = "Website"
    description = "Watch any page: alert when text appears, disappears, or the page changes"
    color = "#38BDF8"
    icon = "globe"
    order = 90
    default_delay_ms = 60_000
    min_delay_ms = 5_000
    fields = [
        Field("url", "Page URL", kind="url", required=True, multi=True,
              placeholder="https://example.com/products/blue-hoodie",
              help="Put several pages on separate lines to add one task for each. Works when the text is in "
                   "the page itself; text a page only loads later with JavaScript can't be seen."),
        Field("mode", "Alert when", kind="select", default="appears", options=[
            {"value": "appears", "label": "Text appears"},
            {"value": "disappears", "label": "Text disappears"},
            {"value": "changes", "label": "Page changes"},
        ]),
        Field("text", "Text to look for", placeholder="Add to cart",
              help="Matched against the words shown on the page, not its HTML. Not used for “Page changes”."),
        Field("case_sensitive", "Match case", kind="toggle", default=False, advanced=True,
              help="When off, “add to cart” also matches “ADD TO CART”."),
    ]

    @classmethod
    def validate(cls, config: dict) -> dict:
        out = super().validate(config)
        out["url"] = normalize_page_url(out["url"])
        out["text"] = " ".join(out["text"].split())
        if out["mode"] != "changes" and not out["text"]:
            raise ValueError("Text to look for is required, unless you choose “Page changes”")
        return out

    @classmethod
    def target_label(cls, config: dict) -> str:
        url = str(config.get("url") or "")
        host = host_of(url)
        return truncate(host + urlsplit(url).path.rstrip("/"), LABEL_LIMIT) if host else url

    # --- running ---------------------------------------------------------------------
    def __init__(self, ctx):
        super().__init__(ctx)
        self.url = self.config["url"]
        self.mode = self.config.get("mode") if self.config.get("mode") in MODES else "appears"
        self.needle = self.config.get("text") or ""
        self.kind = _alert_kind(self.mode, self.needle)
        words = [re.escape(word) for word in self.needle.split()]
        flags = 0 if self.config.get("case_sensitive") else re.IGNORECASE
        self.pattern = re.compile(r"\s+".join(words), flags) if words else None
        self._empty_warned = False

    def check(self) -> None:
        resp = self.http.get(self.url).raise_for_status()
        final_url = resp.url or self.url
        self._check_it_is_the_page(final_url)
        page = parse_page(resp.text, final_url)
        if _BOT_CHECK_TITLE_RE.match(page.title):
            shown = truncate(page.title, 60)
            raise MonitorError(f"{host_of(self.url)} showed a bot check (“{shown}”) instead of the page; "
                               "skipped this check. Proxies or a longer delay can help.")
        if not page.lines and not self._empty_warned:
            self._empty_warned = True
            self.log("The page has no readable text. It may be built by JavaScript in the browser, "
                     "which this monitor can't run.", "warning")
        if self.mode == "changes":
            self._check_changes(page)
        else:
            self._check_text(page)

    def _check_it_is_the_page(self, final_url: str) -> None:
        """During a drop, stores send visitors to a password page, a waiting room or a bot
        check instead. Read as the page, those would flip what was found and send a false
        alert, so the check fails instead (the engine retries) and nothing is recorded."""
        where, usual = _where(final_url), self.state.get("landed_on")
        if where != _where(self.url):
            if where[1].endswith(_INTERSTITIAL_PATHS) or "queue-it" in where[0]:
                raise MonitorError(f"{host_of(self.url)} sent a password, queue or bot-check page instead of the "
                                   "page; skipped this check")
            if usual is not None and where != usual:
                raise MonitorError(f"The page redirected to {where[0]}{where[1] or '/'} instead of the usual "
                                   "page; skipped this check")
        if usual is None:
            # The first check's landing page is the usual one, redirects included (to https,
            # www., a canonical path, a country version of the store, ...).
            self.state["landed_on"] = where
            self.ctx.save_state()

    def _check_text(self, page: Page) -> None:
        match = self.pattern.search(page.text) if self.pattern else None
        found = match is not None
        shown = f"“{self.needle}”"
        self.ctx.set_status(f"{shown} is on the page" if found else f"{shown} is not on the page")
        was_found = self.state.get("found")
        if was_found == found:
            return
        self.state["found"] = found
        self.ctx.save_state()
        if was_found is None:  # first check: remember, never alert
            now = "is already on the page" if found else "is not on the page yet"
            if self.mode == "appears":
                when = "the next time it appears" if found else "when it appears"
            else:
                when = "when it disappears" if found else "if it shows up and then disappears"
            self.log(f"First check: {shown} {now}. You'll get an alert {when}.")
            return
        if found != (self.mode == "appears"):
            # The opposite transition re-arms the alert; worth a line in the log only.
            self.log(f"{shown} is {'back on' if found else 'no longer on'} the page")
            return
        alert = self._new_alert(page, f"{shown} is {'now on' if found else 'no longer on'} the page.")
        if match is not None:
            alert.add_field("On the page", _escape_md(self._context(page.text, match)), inline=False)
        self.alert(alert)

    def _check_changes(self, page: Page) -> None:
        digest = hashlib.sha256("\n".join(page.lines).encode("utf-8")).hexdigest()
        count = len(page.lines)
        self.ctx.set_status(f"Watching {count:,} line{'' if count == 1 else 's'} of text")
        old_digest, old_lines = self.state.get("hash"), self.state.get("lines")
        if digest == old_digest:
            return
        lines = _saved_lines(page.lines)
        self.state.update(hash=digest, lines=lines)
        self.ctx.save_state()
        if old_digest is None:  # first check: remember, never alert
            self.log("First check: saved the page's text. You'll get an alert when it changes.")
            return
        alert = self._new_alert(page, "The page's text changed.")
        removed, added, left_out = change_excerpt(old_lines if isinstance(old_lines, list) else [], lines)
        alert.add_field("Removed", "\n".join(removed), inline=False)
        alert.add_field("Added", "\n".join(added), inline=False)
        if left_out:
            alert.description += f" {left_out} more changed line{'s' if left_out != 1 else ''} not shown."
        self.alert(alert)

    def _new_alert(self, page: Page, description: str) -> Alert:
        return Alert(kind=self.kind, title=truncate(page.title or host_of(self.url), 200),
                     url=self.url, image=page.image, description=description)

    @staticmethod
    def _context(text: str, match: re.Match) -> str:
        start, end = max(0, match.start() - CONTEXT_CHARS), match.end() + CONTEXT_CHARS
        return f"{'…' if start else ''}{text[start:end].strip()}{'…' if end < len(text) else ''}"
