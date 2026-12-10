"""Proxy parsing and rotation.

Accepted line formats (one proxy per line, blank lines and ``#`` comments ignored):

    host:port
    host:port:user:pass
    user:pass@host:port
    http://host:port            https://...   socks5://...   socks5h://...
    http://user:pass@host:port
"""

from __future__ import annotations

import random
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

SCHEMES = ("http", "https", "socks4", "socks5", "socks5h")


@dataclass(frozen=True)
class Proxy:
    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""

    @property
    def _hostport(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host  # IPv6
        return f"{host}:{self.port}"

    @property
    def url(self) -> str:
        auth = ""
        if self.username:
            auth = quote(self.username, safe="") + ":" + quote(self.password, safe="") + "@"
        return f"{self.scheme}://{auth}{self._hostport}"

    @property
    def masked(self) -> str:
        """Safe for logs: never shows the password."""
        user = f"{self.username}:***@" if self.username else ""
        return f"{user}{self._hostport}"


def parse_proxy(line: str) -> Proxy:
    line = line.strip()
    if not line:
        raise ValueError("empty line")
    if "://" in line:
        parts = urlsplit(line)
        scheme = parts.scheme.lower()
        if scheme not in SCHEMES:
            raise ValueError(f"unsupported proxy scheme '{scheme}'")
        if not parts.hostname or not parts.port:
            raise ValueError("missing host or port")
        return Proxy(scheme, parts.hostname, int(parts.port),
                     unquote(parts.username or ""), unquote(parts.password or ""))
    ipv6 = re.match(r"^\[([0-9A-Fa-f:.]+)\]:([^:]*)(?::([^:]*):(.*))?$", line)
    if ipv6:  # [::1]:port  or  [::1]:port:user:pass
        host, port, user, pw = ipv6.groups()
        return _make("http", host, port, user or "", pw or "")
    bits = line.split(":")
    if "@" in line and not (len(bits) >= 4 and bits[1].strip().isdigit()):
        # user:pass@host:port (host:port:user:p@ss is handled below)
        auth, _, hostport = line.rpartition("@")
        user, _, pw = auth.partition(":")
        host, _, port = hostport.rpartition(":")
        return _make("http", host, port, user, pw)
    if len(bits) == 2:
        return _make("http", bits[0], bits[1], "", "")
    if len(bits) >= 4:
        # host:port:user:pass  (passwords may themselves contain ':')
        return _make("http", bits[0], bits[1], bits[2], ":".join(bits[3:]))
    raise ValueError("expected host:port or host:port:user:pass")


def _make(scheme: str, host: str, port: str, user: str, pw: str) -> Proxy:
    host = host.strip().strip("[]")
    if not host:
        raise ValueError("missing host")
    try:
        port_n = int(port)
    except ValueError:
        raise ValueError(f"bad port '{port}'") from None
    if not 0 < port_n < 65536:
        raise ValueError(f"bad port '{port}'")
    return Proxy(scheme, host, port_n, user.strip(), pw.strip())


def parse_proxy_list(text_or_lines) -> tuple[list[str], list[str]]:
    """Split pasted text into (valid lines, error messages)."""
    if isinstance(text_or_lines, str):
        lines = text_or_lines.splitlines()
    else:
        lines = list(text_or_lines or [])
    good, errors = [], []
    seen = set()
    for i, raw in enumerate(lines, 1):
        line = str(raw).strip()
        if not line or line.startswith("#"):
            continue
        try:
            parse_proxy(line)
        except ValueError as exc:
            errors.append(f"Line {i}: {exc} ({line[:60]})")
            continue
        if line not in seen:
            seen.add(line)
            good.append(line)
    return good, errors


class ProxyRotator:
    """Hands out proxies round-robin, skipping ones that recently failed.

    Each task gets its own rotator (with a random starting point) so tasks that
    share a proxy list spread across it instead of all hitting proxy #1.
    """

    COOLDOWN_S = 60.0

    def __init__(self, lines: list[str], *, rotate_every_request: bool = True):
        self.proxies: list[Proxy] = []
        for line in lines:
            try:
                self.proxies.append(parse_proxy(line))
            except ValueError:
                continue
        self.rotate_every_request = rotate_every_request
        self._lock = threading.Lock()
        self._idx = random.randrange(len(self.proxies)) if self.proxies else 0
        self._bad_until: dict[Proxy, float] = {}
        self._current: Proxy | None = None

    def __len__(self) -> int:
        return len(self.proxies)

    def __bool__(self) -> bool:
        return bool(self.proxies)

    def next(self) -> Proxy | None:
        """Proxy to use for the next request."""
        if not self.proxies:
            return None
        with self._lock:
            if self._current is not None and not self.rotate_every_request \
                    and self._bad_until.get(self._current, 0) <= time.monotonic():
                return self._current
            now = time.monotonic()
            n = len(self.proxies)
            for step in range(n):
                cand = self.proxies[(self._idx + step) % n]
                if self._bad_until.get(cand, 0) <= now:
                    self._idx = (self._idx + step + 1) % n
                    self._current = cand
                    return cand
            # Everything is cooling down: use the one that recovers first.
            cand = min(self.proxies, key=lambda p: self._bad_until.get(p, 0))
            self._current = cand
            return cand

    def penalize(self, proxy: Proxy | None, seconds: float | None = None) -> None:
        """Bench a proxy after a ban, 429 or connection failure."""
        if proxy is None:
            return
        with self._lock:
            self._bad_until[proxy] = time.monotonic() + (seconds or self.COOLDOWN_S)
            if self._current == proxy:
                self._current = None
