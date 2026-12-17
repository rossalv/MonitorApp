"""Phone access: control MonitorApp from a phone while the monitors run on the PC.

The PC's own dashboard stays on 127.0.0.1 and is trusted. When Settings -> Phone access
is on, a second listener on 0.0.0.0:<remote_port> serves the same UI and API to the
network (home Wi-Fi, or Tailscale away from home). Every API request that arrives
through it needs the cookie a phone gets by pairing with a one-time code shown on the
PC. Trust comes from *which listener* accepted the connection, never from the peer
address or the Host header: a request to the remote port from 127.0.0.1 is remote too.

This module keeps the paired devices (data/devices.json), the pairing code and the
remote listener's life cycle; server.py does the HTTP side.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from .engine import ApiError, Engine
from .util import new_id, now_ms

log = logging.getLogger("monitorapp.remote")

COOKIE = "monitorapp_device"
COOKIE_MAX_AGE = 400 * 24 * 3600  # 34560000 s: the longest a browser keeps a cookie
CLEAR_COOKIE = f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O, U
CODE_LENGTH = 8
PAIRING_TTL_S = 600
# Wrong codes are counted per address, so a device on the network that sends wrong codes
# on purpose can't cancel the code the owner is about to scan: after 5 it is the only one
# that can't use this code any more. All addresses together get 100 tries; then the code
# is cancelled. Even then a guess has a 100 in 32^8 (about 1 in 10^10) chance.
MAX_PAIRING_FAILURES = 5  # per address
MAX_PAIRING_GUESSES = 100  # all addresses together
SEEN_EVERY_MS = 60_000  # last_seen / last_ip are saved at most once a minute per device
NAME_MAX = 40
PC_ONLY = "That can only be done on the computer running MonitorApp"
WRONG_CODE = "Wrong or expired code"

_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")  # a phone's tailnet IPv6 (seen through `tailscale serve`)
_PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


# ----------------------------------------------------------------------------- helpers
def device_cookie(token: str, https: bool = False) -> str:
    """Set-Cookie value for a newly paired device. Secure only when the phone came in over
    https (Tailscale Serve): plain http on the local network or Tailscale (which encrypts
    the traffic itself) couldn't send a Secure cookie back."""
    secure = "; Secure" if https else ""
    return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={COOKIE_MAX_AGE}{secure}"


def token_from_cookies(header: str | None) -> str:
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == COOKIE:
            return value.strip()
    return ""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def normalize_code(text: Any) -> str:
    """What the user typed -> the code as generated: case, spaces and dashes don't
    matter, and O/I/L read as 0/1 (Crockford base32 never uses those letters)."""
    if not isinstance(text, str):
        return ""
    return re.sub(r"[\s-]+", "", text).upper().translate(str.maketrans("OIL", "011"))


def clean_device_name(name: Any) -> str:
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(name or "")).split())
    return text[:NAME_MAX].strip() or "Phone"


def _route_ip(target: str) -> str | None:
    """The address this PC would send from to reach ``target``. Connecting a UDP socket
    only looks up the route: nothing is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target, 9))
            return s.getsockname()[0]
    except OSError:
        return None


def _candidate_ips() -> list[str]:
    # The default route first (the address the phone most likely shares a network with),
    # then the route to Tailscale's own service address, then every address of the host name.
    ips = [_route_ip("8.8.8.8"), _route_ip("100.100.100.100")]
    try:
        ips += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET,
                                                          socket.SOCK_STREAM)]
    except (OSError, UnicodeError):
        pass
    return [ip for ip in ips if ip]


def local_addresses(port: int) -> list[dict]:
    """The PC's IPv4 addresses a phone can reach: private LAN ones (RFC 1918) first, then
    Tailscale ones (100.64.0.0/10). Loopback, link-local and public addresses are left out."""
    lan: list[str] = []
    tailscale: list[str] = []
    for ip in _candidate_ips():
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local:
            continue
        if addr in _TAILSCALE:
            tailscale.append(ip)
        elif any(addr in net for net in _PRIVATE):
            lan.append(ip)
    return [{"kind": kind, "address": ip, "url": f"http://{ip}:{port}/"}
            for kind, ips in (("lan", lan), ("tailscale", tailscale)) for ip in dict.fromkeys(ips)]


def is_loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


# `tailscale serve` (https on the tailnet) proxies to 127.0.0.1:<remote_port>. Asking
# Tailscale for its serve settings takes a moment, so the answer is kept for a while.
SERVE_CACHE_S = 30.0
_NO_WINDOW = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
_serve_cache: dict = {"at": -SERVE_CACHE_S, "port": None, "urls": []}
_serve_lock = threading.Lock()


def _tailscale_exe() -> str | None:
    exe = shutil.which("tailscale")
    if exe:
        return exe
    for path in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                 r"C:\Program Files\Tailscale\tailscale.exe"):
        if os.path.exists(path):
            return path
    return None


def serve_urls_from_status(status: Any, port: int) -> list[str]:
    """The https addresses in `tailscale serve status --json` whose "/" is proxied to this
    computer's phone access port, e.g. ["https://server.tailnet.ts.net/"]."""
    urls: list[str] = []
    web = status.get("Web") if isinstance(status, dict) else None
    if not isinstance(web, dict):
        return urls
    for hostport, conf in web.items():
        handlers = conf.get("Handlers") if isinstance(conf, dict) else None
        root = handlers.get("/") if isinstance(handlers, dict) else None
        target = root.get("Proxy") if isinstance(root, dict) else None
        if not isinstance(target, str) or not isinstance(hostport, str):
            continue
        if "://" not in target:
            target = "http://" + target
        try:
            parts = urlsplit(target)
            target_port = parts.port or 80
        except ValueError:
            continue
        if parts.scheme != "http" or target_port != port or (parts.hostname or "") not in ("127.0.0.1", "localhost"):
            continue
        host, _, serve_port = hostport.rpartition(":")
        if not host:
            continue
        urls.append(f"https://{host}/" if serve_port in ("", "443") else f"https://{host}:{serve_port}/")
    return urls


def tailscale_serve_urls(port: int) -> list[str]:
    """Where `tailscale serve` offers phone access over https (cached; [] without Tailscale)."""
    with _serve_lock:
        if _serve_cache["port"] == port and time.monotonic() - _serve_cache["at"] < SERVE_CACHE_S:
            return list(_serve_cache["urls"])
    urls: list[str] = []
    exe = _tailscale_exe()
    if exe:
        try:
            done = subprocess.run([exe, "serve", "status", "--json"], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=5, **_NO_WINDOW)
            if done.returncode == 0 and done.stdout.strip():
                urls = serve_urls_from_status(json.loads(done.stdout), port)
        except (OSError, subprocess.SubprocessError, ValueError):
            urls = []
    with _serve_lock:
        _serve_cache.update(at=time.monotonic(), port=port, urls=urls)
    return urls


def is_tailscale(ip: str) -> bool:
    """A Tailscale address (100.64.0.0/10 or fd7a:115c:a1e0::/48): the peer came in over the tailnet."""
    try:
        addr = ipaddress.ip_address(ip)
        return addr in (_TAILSCALE if addr.version == 4 else _TAILSCALE_V6)
    except ValueError:
        return False


def _bind_error(exc: OSError, port: int) -> str:
    code = getattr(exc, "winerror", None) or exc.errno
    if code in (errno.EADDRINUSE, 10048):
        return f"Port {port} is already used by another program. Choose another port."
    if code in (errno.EACCES, 10013):
        return f"Port {port} is blocked or reserved on this PC. Choose another port."
    return f"Could not listen on port {port}: {exc.strerror or exc}"


# ----------------------------------------------------------------------------- devices
class Devices:
    """data/devices.json: [{id, name, token_hash, created_at, last_seen, last_ip}]. Only a
    SHA-256 of each device's token is kept, so the file can't be used to sign in."""

    def __init__(self, storage: Any):
        self.storage = storage
        self._lock = threading.Lock()
        raw = storage.load("devices", [])
        self._items: list[dict] = [
            d for d in (raw if isinstance(raw, list) else [])
            if isinstance(d, dict) and isinstance(d.get("id"), str) and isinstance(d.get("token_hash"), str)
            and d["token_hash"].isascii()]

    def add(self, name: str, ip: str) -> tuple[dict, str]:
        token = secrets.token_urlsafe(32)
        now = now_ms()
        device = {"id": new_id("d"), "name": name, "token_hash": hash_token(token), "created_at": now,
                  "last_seen": now, "last_ip": ip}
        with self._lock:
            items = [*self._items, device]
            self.storage.save("devices", items)  # first: a device that isn't saved doesn't exist
            self._items = items
        return dict(device), token

    def authenticate(self, token: str, ip: str) -> dict | None:
        """The device this token belongs to (and note when and where it was seen), or None."""
        if not token:
            return None
        digest = hash_token(token)
        with self._lock:
            for d in self._items:
                if hmac.compare_digest(d["token_hash"], digest):
                    now = now_ms()
                    if now - (d.get("last_seen") or 0) >= SEEN_EVERY_MS:
                        d["last_seen"], d["last_ip"] = now, ip
                        try:
                            self.storage.save("devices", self._items)
                        except OSError as exc:
                            log.warning("Could not save devices.json: %s", exc)
                    return dict(d)
        return None

    def get(self, device_id: str) -> dict | None:
        with self._lock:
            return next((dict(d) for d in self._items if d["id"] == device_id), None)

    def remove(self, device_id: str) -> dict | None:
        with self._lock:
            device = next((d for d in self._items if d["id"] == device_id), None)
            if device is not None:
                items = [d for d in self._items if d is not device]
                self.storage.save("devices", items)
                self._items = items
        return device

    def public(self, current_id: str | None = None) -> list[dict]:
        with self._lock:
            return [{"id": d["id"], "name": d.get("name") or "Phone", "created_at": d.get("created_at"),
                     "last_seen": d.get("last_seen"), "last_ip": d.get("last_ip") or "",
                     "current": d["id"] == current_id} for d in self._items]


# ----------------------------------------------------------------------------- phone access
class RemoteAccess:
    """The remote listener, the paired devices and the pairing code.

    ``make_listener(port)`` returns a bound, not yet serving, server whose requests are
    all treated as remote (server.make_server(..., remote=True))."""

    def __init__(self, engine: Engine, make_listener: Callable[[int], Any]):
        self.engine = engine
        self.bus = engine.bus
        self.devices = Devices(engine.storage)
        self.local_port: int | None = None  # the dashboard's own port: phone access must use another
        self._make_listener = make_listener
        self._switch = threading.Lock()  # one start/stop of the listener at a time
        self._lock = threading.Lock()  # the fields below (never held while waiting for the listener)
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._error = ""
        self._closed = False
        self._pairing: dict | None = None  # {code, expires_at, failures: {ip: n}, guesses, timer}
        self._streams: dict[queue.Queue, str] = {}  # open /api/events of paired devices -> device id
        self._quiet_until = 0  # see pair()

    # -- status -----------------------------------------------------------------------
    def status(self, current_id: str | None = None) -> dict:
        settings = self.engine.get_settings()
        with self._lock:
            listening, error, p = self._server is not None, self._error, self._pairing
        port = settings["remote_port"]
        return {
            "enabled": bool(settings["remote_access"]),
            "listening": listening,
            "port": port,
            "error": error,
            "tailscale_only": bool(settings["remote_tailscale_only"]),
            "addresses": self._addresses(port),
            "devices": self.devices.public(current_id),
            "pairing": {"active": p is not None, "expires_at": p["expires_at"] if p else None},
        }

    def _addresses(self, port: int) -> list[dict]:
        """Where phones can reach this computer: with "Tailscale only" on, the LAN ones are left out."""
        addresses = local_addresses(port)
        if self.engine.get_settings()["remote_tailscale_only"]:
            addresses = [a for a in addresses if a["kind"] == "tailscale"]
        # https through `tailscale serve` first: iPhones reload plain http pages on every tap.
        https = [{"kind": "tailscale_https", "address": urlsplit(url).hostname or "", "url": url}
                 for url in tailscale_serve_urls(port)]
        return https + addresses

    def peer_allowed(self, ip: str) -> bool:
        """Whether the remote listener takes a connection from ``ip`` at all (pairing and
        the device cookie still apply). With "Tailscale only" on, only tailnet addresses:
        on a server with a public address, nobody else even gets the pairing page."""
        if is_loopback(ip):
            return True  # maybe `tailscale serve`: request_allowed() decides once the headers are in
        return self.request_allowed(ip)

    def request_allowed(self, ip: str, funnel: bool = False) -> bool:
        """Whether a request from ``ip`` is served: the phone's own address, or the one that
        `tailscale serve` forwards (a plain connection from this computer counts as 127.0.0.1).
        ``funnel``: `tailscale serve` marked it as coming from the internet through Tailscale
        Funnel, which "Tailscale only" refuses whatever the forwarded address."""
        return not self.engine.get_settings()["remote_tailscale_only"] or (is_tailscale(ip) and not funnel)

    def publish(self) -> None:
        # Every stream gets the same object; server.py marks its own device as current.
        self.bus.publish("remote", self.status())

    # -- the listener -------------------------------------------------------------------
    def apply(self, reconnect: bool = False) -> None:
        """Start, stop or move the remote listener to match the settings (thread-safe).
        A port that can't be bound is reported in status()["error"]; the dashboard
        itself is never affected. ``reconnect``: restart a running listener anyway, so that
        open connections are dropped (after "Tailscale only" was turned on)."""
        with self._switch:
            settings = self.engine.get_settings()  # read here: the last switch sees the newest settings
            enabled, port = bool(settings["remote_access"]), settings["remote_port"]
            if self._closed:
                return
            old = self._server
            unchanged = ((old is not None and enabled and old.server_address[1] == port)
                         or (old is None and not enabled and not self._error))
            if reconnect and old is not None and enabled:
                unchanged = False
            if not unchanged:  # (unchanged: e.g. a new port while it is off; only the status changes)
                self._stop_listener()
                if enabled:
                    self._start_listener(port)
                else:
                    self._set(None, None, "")
            server, error = self._server, self._error
        if not unchanged and server is not None:
            urls = ", ".join(a["url"] for a in self._addresses(port))
            self.bus.log("info", f"Phone access is on: {urls}" if urls else f"Phone access is on (port {port})")
        elif not unchanged and error:
            self.bus.log("warning", f"Phone access could not start: {error}")
        elif not unchanged and old is not None:
            self.bus.log("info", "Phone access is off: phones are disconnected (they stay paired)")
        self.publish()

    def _set(self, server: Any, thread: threading.Thread | None, error: str) -> None:
        with self._lock:
            self._server, self._thread, self._error = server, thread, error

    def _start_listener(self, port: int) -> None:
        if port == self.local_port:
            self._set(None, None, f"Port {port} is the dashboard's own port. Choose another port.")
            return
        try:
            server = self._make_listener(port)
        except OSError as exc:
            self._set(None, None, _bind_error(exc, port))
            return
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25},
                                  name="http-remote", daemon=True)
        thread.start()
        self._set(server, thread, "")

    def _stop_listener(self) -> None:
        """Stop accepting, then close every open connection of the remote listener (event
        streams and kept-alive connections) and wait briefly for their threads."""
        with self._lock:
            server, thread = self._server, self._thread
            self._server = self._thread = None
            streams = list(self._streams)
        if server is None:
            return
        server.closing = True
        server.shutdown()  # serve_forever returns: no new connections
        server.server_close()
        for q in streams:
            self._kick(q)
        server.close_connections()
        if thread is not None:
            thread.join(2)

    def close(self) -> None:
        """At quit: stop the listener and forget the pairing code."""
        with self._switch:
            self._closed = True
            self._stop_listener()
            with self._lock:
                p, self._pairing = self._pairing, None
        if p is not None:
            p["timer"].cancel()

    # -- event streams of paired devices -----------------------------------------------------
    def track_stream(self, q: queue.Queue, device_id: str) -> bool:
        """Remember a device's open /api/events stream so removing the device closes it.
        False if the device was removed meanwhile."""
        with self._lock:
            if self.devices.get(device_id) is None:
                return False
            self._streams[q] = device_id
        return True

    def untrack_stream(self, q: queue.Queue) -> None:
        with self._lock:
            self._streams.pop(q, None)

    def _kick(self, q: queue.Queue) -> None:
        q.dead = True  # type: ignore[attr-defined]  # the stream loop closes the connection
        self.bus.unsubscribe(q)
        try:
            q.put_nowait(("", None))  # wake it up
        except queue.Full:
            pass

    # -- pairing --------------------------------------------------------------------------
    def start_pairing(self) -> dict:
        """A new single-use code (replacing any previous one), valid for 10 minutes."""
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        pairing: dict = {"code": code, "expires_at": now_ms() + PAIRING_TTL_S * 1000, "failures": {}, "guesses": 0}
        pairing["timer"] = timer = threading.Timer(PAIRING_TTL_S, self._expire, args=(pairing,))
        timer.daemon = True
        with self._lock:
            old, self._pairing = self._pairing, pairing
        if old is not None:
            old["timer"].cancel()
        timer.start()
        port = self.engine.get_settings()["remote_port"]
        urls = [f"{a['url']}pair?code={code}" for a in self._addresses(port)]
        self.bus.log("info", "Pairing a phone: scan the QR code on the PC with the phone's camera "
                             "(the code works once, for 10 minutes)")
        self.publish()
        return {"code": code, "expires_at": pairing["expires_at"], "urls": urls}

    def _end_pairing(self, pairing: dict) -> bool:
        with self._lock:
            if self._pairing is not pairing:
                return False
            self._pairing = None
        pairing["timer"].cancel()
        return True

    def _expire(self, pairing: dict) -> None:
        if self._end_pairing(pairing):
            self.bus.log("info", "The pairing code expired. Start again on the PC to pair a phone.")
            self.publish()

    def cancel_pairing(self) -> None:
        with self._lock:
            pairing = self._pairing
        if pairing is not None and self._end_pairing(pairing):
            self.bus.log("info", "Pairing cancelled")
            self.publish()

    def pair(self, code: Any, name: Any, ip: str) -> tuple[dict, str] | None:
        """Check a code typed or scanned on a phone. Right: the new device and its token
        (the code is used up). Wrong: None. After 5 wrong codes from one address, that
        address can't use this code any more (not even the right one); other phones still
        can. After 100 wrong codes in all, the code is cancelled."""
        given = normalize_code(code).encode()
        left = 0
        with self._lock:
            pairing = self._pairing
            if pairing is not None and now_ms() >= pairing["expires_at"]:
                pairing = None  # expired a moment ago; the timer ends it
            if pairing is None:
                outcome = "none"
                quiet = now_ms() < self._quiet_until
                if not quiet:
                    self._quiet_until = now_ms() + 60_000
            elif pairing["failures"].get(ip, 0) >= MAX_PAIRING_FAILURES:
                outcome = "blocked"  # already told: say nothing more about this address
            elif hmac.compare_digest(given, pairing["code"].encode()):
                outcome = "ok"
            else:
                pairing["failures"][ip] = pairing["failures"].get(ip, 0) + 1
                pairing["guesses"] += 1
                left = MAX_PAIRING_FAILURES - pairing["failures"][ip]
                outcome = "cancel" if pairing["guesses"] >= MAX_PAIRING_GUESSES else "wrong"
        if outcome == "ok":
            if not self._end_pairing(pairing):  # another phone used it a moment ago
                return None
            device, token = self.devices.add(clean_device_name(name), ip)
            self.bus.log("info", f"Paired a new phone: '{device['name']}' ({ip})")
            self.publish()
            return device, token
        if outcome == "none":
            if not quiet:  # at most once a minute: nobody can flood the log with these
                self.bus.log("warning", f"Someone tried to pair a phone from {ip}, but no pairing code is active")
            return None
        if outcome == "cancel" and self._end_pairing(pairing):
            self.bus.log("warning", f"Pairing cancelled after {MAX_PAIRING_GUESSES} wrong codes from "
                                    f"{len(pairing['failures'])} addresses (the last from {ip}). "
                                    "Start again on the PC to pair a phone.")
            self.publish()
        elif outcome == "wrong" and left > 0:
            self.bus.log("warning", f"Wrong pairing code from {ip} ({left} {'try' if left == 1 else 'tries'} left)")
        elif outcome == "wrong":
            self.bus.log("warning", f"Wrong pairing code from {ip}: {MAX_PAIRING_FAILURES} wrong codes, so it can't "
                                    "try again with this code. Other phones can still pair; for this one, "
                                    "start again on the PC.")
        return None

    # -- devices --------------------------------------------------------------------------
    def remove_device(self, device_id: str, *, signed_out: bool = False) -> dict:
        """Forget a device: its cookie stops working at once and its open event streams close."""
        with self._lock:
            device = self.devices.remove(device_id)
            streams = [q for q, d in self._streams.items() if d == device_id]
        if device is None:
            raise ApiError("That device is not paired any more", 404)
        for q in streams:
            self._kick(q)
        name = device.get("name") or "Phone"
        self.bus.log("info", f"Phone '{name}' signed out" if signed_out else f"Removed phone '{name}'")
        self.publish()
        return device
