"""Discord webhook delivery: turns an ``Alert`` into an embed and posts it from a
single background queue that respects Discord's rate limits."""

from __future__ import annotations

import heapq
import itertools
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Callable

from . import __version__
from .monitors.base import Alert
from .util import now_ms, truncate

_logger = logging.getLogger("monitorapp.discord")

WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+/?(?:\?.*)?$"
)
USER_AGENT = "DiscordBot (https://github.com, 1.0) MonitorApp"


def is_discord_webhook(url: str) -> bool:
    return bool(WEBHOOK_RE.match((url or "").strip()))


def mask_webhook(url: str) -> str:
    """``.../webhooks/123/abcdef...`` -> ``.../webhooks/123/abcd…`` for logs."""
    m = re.match(r"^(.*?/webhooks/\d+/)([\w-]{4})[\w-]*", url or "")
    return f"{m.group(1)}{m.group(2)}…" if m else (url[:40] + "…" if len(url) > 40 else url)


def build_payload(alert: Alert, *, task_name: str = "", username: str = "", avatar_url: str = "",
                  content: str = "") -> dict:
    embed: dict = {
        "title": truncate(alert.title or alert.kind_label, 256),
        "color": alert.resolved_color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if alert.url:
        embed["url"] = alert.url
    author = " · ".join(x for x in (alert.kind_label, alert.store) if x)
    if author:
        embed["author"] = {"name": truncate(author, 256)}
    if alert.description:
        embed["description"] = truncate(alert.description, 4000)
    if alert.image:
        embed["thumbnail"] = {"url": alert.image}

    fields: list[dict] = []
    if alert.price:
        fields.append({"name": "Price", "value": truncate(alert.price, 1024), "inline": True})
    for f in alert.fields:
        fields.append({"name": truncate(str(f.get("name") or "​"), 256),
                       "value": truncate(str(f.get("value") or "​"), 1024),
                       "inline": bool(f.get("inline", True))})
    fields.extend(_link_fields(alert.links))
    if fields:
        embed["fields"] = fields[:25]
    # The version tells apart two MonitorApp copies posting to the same channel.
    footer = " · ".join(x for x in (f"MonitorApp {__version__}", alert.footer or task_name) if x)
    embed["footer"] = {"text": truncate(footer, 2048)}
    _fit_embed(embed)

    payload: dict = {"embeds": [embed]}
    if username:
        payload["username"] = truncate(username, 80)
    if avatar_url:
        payload["avatar_url"] = avatar_url
    if content:
        payload["content"] = truncate(content, 2000)
        payload["allowed_mentions"] = {"parse": ["everyone", "roles", "users"]}
    else:
        payload["allowed_mentions"] = {"parse": []}
    return payload


EMBED_TOTAL_LIMIT = 6000  # title + description + field names/values + footer + author, per message


def _embed_size(embed: dict) -> int:
    return (len(embed.get("title", "")) + len(embed.get("description", "")) + len(embed["footer"]["text"])
            + len(embed.get("author", {}).get("name", ""))
            + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", [])))


def _fit_embed(embed: dict) -> None:
    """Discord rejects (HTTP 400) an embed over 6000 characters in total: shorten the
    description (keeping 500 characters), then drop fields from the end."""
    over = _embed_size(embed) - EMBED_TOTAL_LIMIT
    if over > 0 and len(embed.get("description", "")) > 500:
        desc = embed["description"]
        embed["description"] = truncate(desc, max(500, len(desc) - over))
        over -= len(desc) - len(embed["description"])
    fields = embed.get("fields", [])
    while over > 0 and fields:
        dropped = fields.pop()
        over -= len(dropped["name"]) + len(dropped["value"])
    if not fields:
        embed.pop("fields", None)


def _link_fields(links: list[dict]) -> list[dict]:
    """Pack ``[label](url)`` links into as few 1024-char fields as possible."""
    out: list[dict] = []
    chunk: list[str] = []
    size = 0
    for link in links:
        piece = f"[{_escape_md(link.get('label', 'Link'))}]({link.get('url', '')})"
        if len(piece) > 1024:
            continue
        if size + len(piece) + 3 > 1024 and chunk:
            out.append(chunk)
            chunk, size = [], 0
        chunk.append(piece)
        size += len(piece) + 3
    if chunk:
        out.append(chunk)
    name = "Links"
    return [{"name": name if i == 0 else "​", "value": " · ".join(c), "inline": False}
            for i, c in enumerate(out)]


def _escape_md(text: str) -> str:
    return re.sub(r"([\[\]\(\)*_~`|])", r"\\\1", str(text))


def post_webhook(url: str, payload: dict, timeout: float = 15) -> tuple[int, dict, str]:
    """POST once. Returns (status, lower-cased headers, body text). status 0 = network error."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body
    except Exception as exc:  # network, DNS, TLS
        return 0, {}, f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"


def _discord_error(status: int, body: str) -> str:
    if status and not body.strip():
        try:
            return f"HTTP {status}: {HTTPStatus(status).phrase}"
        except ValueError:
            return f"HTTP {status}"
    try:
        data = json.loads(body)
        msg = data.get("message") or body
        if "errors" in data:
            msg += f" {json.dumps(data['errors'])[:300]}"
        return f"HTTP {status}: {msg}"
    except (ValueError, AttributeError):
        if status == 403 and "1010" in body:
            return "HTTP 403: blocked by Discord's firewall (error 1010)"
        return f"HTTP {status}: {body[:200]}" if status else body[:200]


@dataclass
class Delivery:
    """One webhook message waiting to go out."""

    url: str
    payload: dict
    label: str = ""                              # e.g. the task name, for log lines
    meta: dict = field(default_factory=dict)     # JSON data handed back with each result
    created: int = field(default_factory=now_ms)  # wall clock, so the retry window spans a restart
    failures: int = 0                            # transient failures so far (sets the next delay)
    rate_limited: int = 0                        # 429s in a row

    def to_json(self) -> dict:
        return {"url": self.url, "payload": self.payload, "label": self.label, "meta": self.meta,
                "created": self.created}


class DiscordNotifier:
    """Posts webhook messages from one worker thread, in order and within Discord's
    rate limits.

    A transient failure (network error, HTTP 5xx, a 429 that keeps coming back)
    parks the message and retries it later with growing delays, for up to
    ``RETRY_FOR_S``; fresh messages keep going out meanwhile. Any other 4xx fails
    at once: a deleted webhook or a rejected embed will not start working.
    ``on_result(delivery, status, error)`` hears every outcome: ``"retrying"``,
    ``"sent"`` or ``"failed"`` (the default just logs failures).
    """

    MAX_RATE_LIMITS = 5      # 429s in a row before a message counts as failing
    RETRY_BASE_S = 2.0       # first retry delay, doubling each time...
    RETRY_MAX_S = 600.0      # ...up to this
    RETRY_FOR_S = 3600.0     # then give up: the alert is stale by now
    INFLIGHT_GRACE_S = 1.0   # on quit, how long past the deadline to wait for the post in flight

    def __init__(self, log: Callable[[str, str], None], poster=post_webhook,
                 on_result: Callable[[Delivery, str, str], None] | None = None):
        self._log = log
        self._post = poster
        self._on_result = on_result or self._log_result
        self._cond = threading.Condition()
        self._fresh: deque[Delivery] = deque()
        self._later: list[tuple[float, int, Delivery]] = []  # heap of (due, seq, delivery)
        self._seq = itertools.count()
        self._inflight: Delivery | None = None
        self._deadline: float | None = None   # set by flush(): the app is quitting
        self._unsent: list[Delivery] = []     # set aside while quitting, for the next start
        self._closed = False
        self._buckets: dict[str, float] = {}  # webhook -> monotonic time it is usable again
        self.sent = 0
        self.failed = 0
        self._thread = threading.Thread(target=self._run, name="discord-notifier", daemon=True)
        self._thread.start()

    def send(self, webhook_url: str, payload: dict, *, label: str = "", meta: dict | None = None,
             created: int | None = None) -> None:
        delivery = Delivery(webhook_url, payload, label, dict(meta or {}), created or now_ms())
        with self._cond:
            self._fresh.append(delivery)
            self._cond.notify_all()

    def pending(self) -> int:
        with self._cond:
            return len(self._fresh) + len(self._later) + (self._inflight is not None)

    def flush(self, timeout: float) -> list[dict]:
        """For quitting: try to send everything still queued within ``timeout``
        seconds, parked retries included. Returns what is still unsent (as JSON, to
        save for the next start). Nothing more is sent after this.

        A post still in flight at the deadline gets up to ``INFLIGHT_GRACE_S`` more
        to finish (its HTTP timeout is already cut to the time left), so an alert
        that does go out is not also saved for the next start. If it still hasn't
        finished, nobody knows whether Discord got it: it is saved anyway (at least
        once: a rare duplicate beats a lost alert)."""
        with self._cond:
            self._deadline = time.monotonic() + timeout
            parked = [d for _, _, d in sorted(self._later)]  # older than the fresh ones
            self._later.clear()
            self._fresh.extendleft(reversed(parked))
            self._cond.notify_all()
            while self._fresh or self._later or self._inflight is not None:
                left = self._deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
            self._closed = True  # the worker starts nothing new from here on
            grace_end = time.monotonic() + self.INFLIGHT_GRACE_S
            while self._inflight is not None:
                left = grace_end - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
            unsent = ([self._inflight] if self._inflight is not None else []) + self._unsent \
                + list(self._fresh) + [d for _, _, d in sorted(self._later)]
            self._fresh.clear()
            self._later.clear()
            self._unsent = []
        return [d.to_json() for d in unsent]

    def send_now(self, webhook_url: str, payload: dict) -> tuple[bool, str]:
        """Synchronous send (used by the "Test webhook" button)."""
        if not webhook_url:
            return False, "No webhook URL set"
        for attempt in range(3):
            status, headers, body = self._post(webhook_url, payload)
            if 200 <= status < 300:
                return True, "Sent"
            if status == 429:
                time.sleep(min(5.0, _retry_after_s(headers, body)))
                continue
            return False, _discord_error(status, body)
        return False, "Rate limited by Discord, try again in a moment"

    # -- worker ------------------------------------------------------------------------
    def _run(self) -> None:
        while True:
            delivery = self._take()
            try:
                self._deliver(delivery)
            except Exception as exc:  # never let the worker die
                self._finish(delivery, "failed", f"Unexpected error: {type(exc).__name__}: {exc}")
            finally:
                with self._cond:
                    self._inflight = None
                    self._cond.notify_all()

    def _take(self) -> Delivery:
        """The next message: a parked one that is due, else the oldest fresh one."""
        with self._cond:
            while True:
                now = time.monotonic()
                if self._closed:
                    delivery = None
                elif self._later and self._later[0][0] <= now:
                    delivery = heapq.heappop(self._later)[2]
                elif self._fresh:
                    delivery = self._fresh.popleft()
                else:
                    delivery = None
                if delivery is not None:
                    self._inflight = delivery
                    return delivery
                self._cond.wait(self._later[0][0] - now if self._later and not self._closed else None)

    def _park(self, delivery: Delivery, due: float) -> None:
        with self._cond:
            if self._deadline is not None and due >= self._deadline:
                self._unsent.append(delivery)  # quitting: no time left, keep it for the next start
            else:
                heapq.heappush(self._later, (due, next(self._seq), delivery))
            self._cond.notify_all()

    def _deliver(self, d: Delivery) -> None:
        now = time.monotonic()
        free_at = self._buckets.get(d.url, 0)
        if free_at > now:  # this webhook's rate limit is used up: wait without holding up others
            self._park(d, free_at)
            return
        # While quitting, keep the post within the time left (plus a little, so it can
        # still finish inside flush()'s grace for the post in flight).
        timeout = 15.0 if self._deadline is None \
            else max(self.INFLIGHT_GRACE_S / 2, min(15.0, self._deadline - now))
        status, headers, body = self._post(d.url, d.payload, timeout=timeout)
        if 200 <= status < 300:
            if headers.get("x-ratelimit-remaining") == "0":
                self._buckets[d.url] = time.monotonic() + _float(headers.get("x-ratelimit-reset-after"), 1.0)
            self._finish(d, "sent", "")
            return
        if status == 429:
            retry = _retry_after_s(headers, body)
            self._buckets[d.url] = time.monotonic() + retry
            d.rate_limited += 1
            if d.rate_limited < self.MAX_RATE_LIMITS:
                self._log("warning", f"Discord rate limit, retrying in {retry:.1f}s")
                self._park(d, self._buckets[d.url])
                return
            error = "Discord keeps rate-limiting this webhook"
        elif status == 0:
            error = f"Couldn't reach Discord ({body[:200]})" if body else "Couldn't reach Discord"
        elif status >= 500:
            error = _discord_error(status, body)
        else:  # 4xx: retrying will not help
            self._finish(d, "failed", _discord_error(status, body))
            return
        self._retry_later(d, error)

    def _retry_later(self, d: Delivery, error: str) -> None:
        if self._deadline is None and now_ms() - d.created >= self.RETRY_FOR_S * 1000:
            self._finish(d, "failed", f"{error} (gave up after retrying for {_duration(self.RETRY_FOR_S)})")
            return
        delay = min(self.RETRY_MAX_S, self.RETRY_BASE_S * 2 ** d.failures)
        d.failures += 1
        d.rate_limited = 0
        self._report(d, "retrying", error)
        self._park(d, max(time.monotonic() + delay, self._buckets.get(d.url, 0)))

    def _finish(self, d: Delivery, status: str, error: str) -> None:
        if status == "sent":
            self.sent += 1
        else:
            self.failed += 1
        self._report(d, status, error)

    def _report(self, d: Delivery, status: str, error: str) -> None:
        try:
            self._on_result(d, status, error)
        except Exception:
            _logger.exception("Discord result handler failed")

    def _log_result(self, d: Delivery, status: str, error: str) -> None:
        if status == "failed":
            what = f" for {d.label}" if d.label else ""
            self._log("error", f"Discord webhook failed{what}: {error}")


def _duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:g} hour" + ("" if seconds == 3600 else "s")
    if seconds >= 60:
        return f"{seconds / 60:g} min"
    return f"{seconds:g}s"


def _float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _retry_after_s(headers: dict, body: str) -> float:
    try:
        data = json.loads(body)
        if isinstance(data, dict) and "retry_after" in data:
            ra = float(data["retry_after"])
            # Very old API versions reported milliseconds.
            return max(0.25, ra / 1000 if ra > 60 else ra)
    except (ValueError, TypeError):
        pass
    return max(0.25, _float(headers.get("retry-after"), 1.0))
