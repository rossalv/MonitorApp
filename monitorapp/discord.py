"""Discord webhook delivery: turns an ``Alert`` into an embed and posts it from a
single background queue that respects Discord's rate limits."""

from __future__ import annotations

import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Callable

from .monitors.base import Alert
from .util import truncate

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
    footer = alert.footer or (f"MonitorApp · {task_name}" if task_name else "MonitorApp")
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


class DiscordNotifier:
    """Single worker thread so bursts of alerts queue up instead of getting 429'd."""

    MAX_ATTEMPTS = 5

    def __init__(self, log: Callable[[str, str], None], poster=post_webhook):
        self._log = log
        self._post = poster
        self._q: queue.Queue = queue.Queue()
        self._buckets: dict[str, float] = {}  # webhook -> monotonic time it is usable again
        self._thread = threading.Thread(target=self._run, name="discord-notifier", daemon=True)
        self._thread.start()
        self.sent = 0
        self.failed = 0

    def send(self, webhook_url: str, payload: dict, *, label: str = "") -> None:
        self._q.put((webhook_url, payload, label))

    def pending(self) -> int:
        return self._q.qsize()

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

    def _run(self) -> None:
        while True:
            url, payload, label = self._q.get()
            try:
                self._deliver(url, payload, label)
            except Exception as exc:  # never let the worker die
                self.failed += 1
                self._log("error", f"Discord: unexpected error: {exc}")

    def _deliver(self, url: str, payload: dict, label: str) -> None:
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            wait = self._buckets.get(url, 0) - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, 30))
            status, headers, body = self._post(url, payload)
            if 200 <= status < 300:
                self.sent += 1
                if headers.get("x-ratelimit-remaining") == "0":
                    self._buckets[url] = time.monotonic() + _float(headers.get("x-ratelimit-reset-after"), 1.0)
                return
            if status == 429:
                retry = _retry_after_s(headers, body)
                self._buckets[url] = time.monotonic() + retry
                self._log("warning", f"Discord rate limit, retrying in {retry:.1f}s")
                continue
            if status == 0 or status >= 500:
                if attempt < self.MAX_ATTEMPTS:
                    time.sleep(min(30, 2 ** attempt))
                    continue
            self.failed += 1
            what = f" for {label}" if label else ""
            self._log("error", f"Discord webhook failed{what}: {_discord_error(status, body)}")
            return
        self.failed += 1
        self._log("error", f"Discord webhook gave up after {self.MAX_ATTEMPTS} attempts")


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
