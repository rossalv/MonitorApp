"""What a phone may point MonitorApp at.

A paired phone can make the app fetch pages, post webhooks and connect through
proxies at addresses it chooses. If those were this computer's own addresses, a
phone could read and poke other services running here (a page task's text comes back
in alerts). So the phone's requests (server.py, when ``client.remote``) are checked
here first: a URL or proxy host that is, or resolves to, a loopback, unspecified,
link-local or one of this computer's own addresses is refused. The PC is trusted and
never checked; the engine knows nothing about this.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Iterable
from urllib.parse import urlsplit

from . import remote
from .engine import ApiError

THIS_COMPUTER = "A phone can't point MonitorApp at this computer's own addresses. Do this on the computer."


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:  # 127.1, 2130706433, 0x7f000001: shorthand forms that still mean 127.0.0.1
        return ipaddress.ip_address(socket.inet_aton(host))
    except (OSError, ValueError):
        return None


def _resolve(host: str) -> list[str]:
    """Every address ``host`` resolves to. A name that can't be looked up gives none:
    the app couldn't connect to it either, so that's no reason to refuse."""
    try:
        return [str(info[4][0]) for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]
    except (OSError, UnicodeError, ValueError):
        return []


def points_here(host: str, own: set[str] | None = None) -> bool:
    """True if ``host`` is, or resolves to, this computer (or a link-local address)."""
    host = (host or "").strip().strip("[]").rstrip(".").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    literal = _literal_ip(host.split("%", 1)[0])
    addresses = [str(literal)] if literal else _resolve(host)
    if own is None:
        own = set(remote._candidate_ips())
    for text in addresses:
        try:
            ip = ipaddress.ip_address(text.split("%", 1)[0])
        except ValueError:
            continue
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_unspecified or ip.is_link_local or str(ip) in own:
            return True
    return False


def url_host(url: str) -> str:
    """The host a URL (or a bare ``store.com/path``, as the forms accept) points at."""
    url = (url or "").strip()
    if "://" not in url:
        url = "http://" + url.lstrip("/")
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def refuse_this_computer(urls: Iterable[str] = (), hosts: Iterable[str] = ()) -> None:
    """Raise a 400 ApiError if any of these URLs or hosts point at this computer."""
    wanted = [url_host(str(u)) for u in urls if u and str(u).strip()] + [str(h) for h in hosts if h]
    if not wanted:
        return
    own = set(remote._candidate_ips())
    if any(points_here(host, own) for host in wanted):
        raise ApiError(THIS_COMPUTER)
