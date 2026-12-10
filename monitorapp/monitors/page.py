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
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from ..util import host_of, normalize_url, truncate
from .base import Alert, BaseMonitor, Field, register

# Alert kind sent for each mode.
MODE_KINDS = {"appears": "available", "disappears": "sold_out", "changes": "info"}

LABEL_LIMIT = 48           # target label in the Tasks table
CONTEXT_CHARS = 70         # text shown either side of a match
EXCERPT_LIMIT = 900        # total size of the "what changed" excerpt
EXCERPT_LINES = 8          # changed lines shown in one alert
EXCERPT_LINE_LIMIT = 160   # one changed line in the excerpt
SAVED_TEXT_LIMIT = 100_000  # page text kept in the saved state to describe the next change

# A tag's attributes; quoted values may contain ">" (e.g. x-show="count > 0"). The lookahead
# keeps broken markup (a "<tag" with no ">" after it) from making the search quadratic.
_ATTRS = r"""(?=[^>]*>)(?:[^>"']|"[^"]*"|'[^']*')*"""
# Elements whose content is never shown (or not part of the page body).
_HIDDEN_RE = re.compile(
    rf"<(head|script|style|noscript|template|svg|iframe|object)\b{_ATTRS}>.*?</\1\s*>", re.I | re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>", re.S)
# Tags that start a new line on screen; any other tag is removed without a gap.
_BREAK_RE = re.compile(
    r"<(?:br|hr|/?(?:p|div|li|ul|ol|dl|dt|dd|h[1-6]|tr|td|th|table|thead|tbody|tfoot|caption|section|article"
    r"|header|footer|main|nav|aside|form|fieldset|legend|figure|figcaption|blockquote|pre|address|details"
    rf"|summary|button|option|label|select|textarea))\b{_ATTRS}>", re.I)
# Like a browser, "<" only starts a tag before a letter, "/", "!" or "?": "under < $50" is text.
_TAG_RE = re.compile(rf"</?[a-zA-Z]{_ATTRS}>|</?[a-zA-Z][^>]*>|<[!?][^>]*>")
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.I | re.S)
_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+)""")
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


def visible_lines(markup: str) -> list[str]:
    """The text a visitor would read, as lines with whitespace collapsed."""
    text = _COMMENT_RE.sub(" ", markup)
    text = _HIDDEN_RE.sub("\n", text)
    text = _BREAK_RE.sub("\n", text)
    text = html.unescape(_TAG_RE.sub("", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return [line for line in lines if line]


def parse_page(markup: str, base_url: str) -> Page:
    markup = _COMMENT_RE.sub(" ", markup)
    found = _TITLE_RE.search(markup)
    title = " ".join(html.unescape(_TAG_RE.sub("", found.group(1))).split()) if found else ""
    return Page(title=title, lines=visible_lines(markup), image=_share_image(markup, base_url))


def _share_image(markup: str, base_url: str) -> str:
    """The page's preview picture (``og:image``), used as the alert thumbnail."""
    for tag in _META_RE.findall(markup):
        attrs = {k.lower(): v.strip("\"'") for k, v in _ATTR_RE.findall(tag)}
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
        self.mode = self.config.get("mode") if self.config.get("mode") in MODE_KINDS else "appears"
        self.needle = self.config.get("text") or ""
        words = [re.escape(word) for word in self.needle.split()]
        flags = 0 if self.config.get("case_sensitive") else re.IGNORECASE
        self.pattern = re.compile(r"\s+".join(words), flags) if words else None
        self._empty_warned = False

    def check(self) -> None:
        resp = self.http.get(self.url).raise_for_status()
        page = parse_page(resp.text, resp.url or self.url)
        if not page.lines and not self._empty_warned:
            self._empty_warned = True
            self.log("The page has no readable text. It may be built by JavaScript in the browser, "
                     "which this monitor can't run.", "warning")
        if self.mode == "changes":
            self._check_changes(page)
        else:
            self._check_text(page)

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
            wanted = "appears" if self.mode == "appears" else "disappears"
            now = "is on the page" if found else "is not on the page yet"
            self.log(f"First check: {shown} {now}. You'll get an alert when it {wanted}.")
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
        return Alert(kind=MODE_KINDS[self.mode], title=truncate(page.title or host_of(self.url), 200),
                     url=self.url, image=page.image, description=description)

    @staticmethod
    def _context(text: str, match: re.Match) -> str:
        start, end = max(0, match.start() - CONTEXT_CHARS), match.end() + CONTEXT_CHARS
        return f"{'…' if start else ''}{text[start:end].strip()}{'…' if end < len(text) else ''}"
