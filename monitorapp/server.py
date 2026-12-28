"""Web server: serves the UI and a small JSON API, plus a Server-Sent Events
stream for live updates.

Two listeners share this code. The *local* one (127.0.0.1) is the PC's own
dashboard. Requests to it must carry a Host of 127.0.0.1/localhost (blocks
DNS-rebinding), and every API request (reads too, except /api/ping) must send the
``X-MonitorApp: 1`` header, which a web page on another origin cannot do without a
CORS preflight that this server never approves, and which a monitor redirected here
by a store never sends. Writes also need a JSON body and no foreign Origin. The
event stream (EventSource can't send headers) refuses browsers that say the request
is not same-origin.

The *remote* one (phone access, see remote.py) exists only while it is turned on.
Every request it accepts is remote, whatever the peer address. It serves the UI
files to anyone (a phone must see the pairing screen), but every API request except
/api/ping and /api/pair needs a paired device's cookie (HttpOnly, SameSite=Strict:
the defence against DNS rebinding and CSRF there, so the Host isn't checked), the
X-MonitorApp header, and for writes an Origin equal to http://<Host>. A few things
can only be done on the PC (see ``local=True`` routes and ``App.update_settings``), and
a phone can't point the app at this computer's own addresses (``App._from_phone``).
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import queue
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, NamedTuple
from urllib.parse import parse_qs, urlsplit

from . import APP_NAME, __version__
from .autobuy import normalize_valor_url
from .engine import ApiError, Engine, switch_value
from .phone_guard import refuse_this_computer
from .proxies import parse_proxy, parse_proxy_list
from .remote import (CLEAR_COOKIE, PC_ONLY, WRONG_CODE, RemoteAccess, device_cookie, is_loopback,
                     token_from_cookies)
from .updater import ON_PHONE, Updater
from .util import scrub_surrogates, valid_port

log = logging.getLogger("monitorapp.server")

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY = 2 * 1024 * 1024
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/manifest+json", ".webmanifest")

# A UI file's URL: plain names only. No backslash, colon, "..", hidden or empty segment:
# on Windows those could name another drive or a network share (\\host\share).
_WEB_PATH = re.compile(r"(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}){1,8}")


class WebFiles:
    """The UI files by URL path ("/js/app.js" -> its Path), read from the web folder
    itself. A request only ever picks an entry, so nothing it sends is turned into a
    file path. Re-read when a file name isn't found, at most every 2 s (a file added
    while running)."""

    def __init__(self, root: Path):
        self.root = root
        self._files: dict[str, Path] = {}
        self._read_at = -1e9
        self._lock = threading.Lock()

    def get(self, url_path: str) -> Path | None:
        if not _WEB_PATH.fullmatch(url_path):
            return None
        found = self._files.get(url_path)
        looks_like_a_file = "." in url_path.rsplit("/", 1)[-1]
        if found is None and looks_like_a_file and time.monotonic() - self._read_at > 2:
            with self._lock:
                self._files, self._read_at = self._scan(), time.monotonic()
            found = self._files.get(url_path)
        return found

    def _scan(self) -> dict[str, Path]:
        files = {}
        for folder, dirs, names in os.walk(self.root):  # does not follow links to folders
            for name in names:
                path = Path(folder, name)
                url = "/" + path.relative_to(self.root).as_posix()
                if _WEB_PATH.fullmatch(url) and path.is_file():
                    files[url] = path
        return files


WEB_FILES = WebFiles(WEB_DIR)

NOT_PAIRED = {"error": "not_paired"}
PHONE_INTERNAL_ERROR = "Something went wrong. Details are in the log on the computer."
REMOTE_OPEN = {("GET", "/api/ping"), ("POST", "/api/pair")}  # the only API calls an unpaired phone may make
BULK_DONE = {"start": "started", "stop": "stopped", "delete": "deleted"}


@dataclass
class Client:
    """Who sent a request: the PC (local listener) or a phone (remote listener)."""
    remote: bool = False
    device: dict | None = None  # the paired device (remote only)
    ip: str = ""
    https: bool = False  # came in over https (through `tailscale serve`)
    set_cookie: str = ""  # a Set-Cookie value a route wants sent back

    @property
    def device_id(self) -> str | None:
        return self.device["id"] if self.device else None


class Route(NamedTuple):
    method: str
    pattern: re.Pattern
    fn: Callable[..., Any]  # fn(query, body, client, **path_groups)
    local: bool  # the PC only: a phone gets 403
    note: str | Callable[[Any, Any], str]  # what a phone did, for the log ("stopped {}": {} = the task)
    status: int = 200  # on success


class App:
    """Routes -> engine calls. Kept separate from the handler for testability."""

    def __init__(self, engine: Engine, on_shutdown: Callable[[], None] | None = None,
                 updater: Updater | None = None):
        self.engine = engine
        self.on_shutdown = on_shutdown
        # In-app updates (app.py starts its checks and connects it to quitting/restarting).
        self.updater = updater or Updater(engine.storage.dir, get_settings=engine.get_settings,
                                          publish=engine.bus.publish, log_fn=engine.bus.log)
        # Phone access. Its listener starts only when remote.apply() finds it turned on.
        self.remote = RemoteAccess(engine, lambda port: make_server(self, "0.0.0.0", port, tries=1, remote=True))
        e = engine
        r: list[Route] = []

        def add(method: str, pattern: str, fn: Callable[..., Any], *, local: bool = False,
                note: str | Callable[[Any, Any], str] = "", status: int = 200) -> None:
            r.append(Route(method, re.compile("^" + pattern + "$"), fn, local, note, status))

        task = "/api/tasks/(?P<tid>[\\w-]+)"
        add("GET", "/api/ping", lambda q, b, c: {"app": APP_NAME, "version": __version__})
        add("GET", "/api/bootstrap", lambda q, b, c: self.bootstrap(c))
        add("GET", "/api/meta", lambda q, b, c: e.meta())
        add("GET", "/api/settings", lambda q, b, c: e.get_settings())
        add("PUT", "/api/settings", lambda q, b, c: self.update_settings(b, c), note="changed settings")
        add("GET", "/api/tasks", lambda q, b, c: e.list_tasks())
        add("POST", "/api/tasks", lambda q, b, c: e.create_tasks(self._from_phone(c, b, task=True)), note=_added_tasks)
        add("POST", "/api/tasks/bulk", lambda q, b, c: self._bulk(b), note=_bulk_done)
        add("GET", task, lambda q, b, c, tid: e.get_task(tid))
        add("PUT", task, lambda q, b, c, tid: e.update_task(tid, self._from_phone(c, b, task=tid)), note="edited {}")
        add("DELETE", task, lambda q, b, c, tid: self._delete_task(tid), note="deleted {}")
        add("POST", task + "/start", lambda q, b, c, tid: self._ok(e.start_task(tid)), note="started {}")
        add("POST", task + "/stop", lambda q, b, c, tid: self._ok(e.stop_task(tid)), note="stopped {}")
        add("POST", task + "/duplicate", lambda q, b, c, tid: e.duplicate_task(tid), note="duplicated {}")
        add("POST", task + "/reset-state", lambda q, b, c, tid: e.reset_state(tid), note="reset {}")
        add("GET", "/api/proxies", lambda q, b, c: e.list_proxy_lists())
        add("POST", "/api/proxies", lambda q, b, c: e.save_proxy_list(self._from_phone(c, b, proxies=True)),
            note=lambda b, res: f"added proxy list {res['name']}")
        add("POST", "/api/proxies/test",
            lambda q, b, c: e.test_proxies(self._from_phone(c, b, proxies=True, url=True)))
        add("PUT", "/api/proxies/(?P<pid>[\\w-]+)",
            lambda q, b, c, pid: e.save_proxy_list(self._from_phone(c, b, proxies=pid), pid),
            note="edited proxy list {}")
        add("DELETE", "/api/proxies/(?P<pid>[\\w-]+)", lambda q, b, c, pid: self._ok(e.delete_proxy_list(pid)),
            note="deleted proxy list {}")
        add("GET", "/api/alerts", lambda q, b, c: e.list_alerts(_int(q, "limit", 200)))
        add("DELETE", "/api/alerts", lambda q, b, c: self._ok(e.clear_alerts()), note="cleared Activity")
        add("GET", "/api/logs", lambda q, b, c: self.logs(q))
        add("DELETE", "/api/logs", lambda q, b, c: self._ok(e.bus.logs.clear()), note="cleared the log")
        add("POST", "/api/webhook/test", lambda q, b, c: e.test_webhook(self._from_phone(c, b, url=True)),
            note="tested the Discord webhook")
        add("GET", "/api/auto-buy", lambda q, b, c: e.auto_buyer.status())
        add("POST", "/api/auto-buy/reset", lambda q, b, c: e.reset_auto_buy(b), note="allowed another auto-buy")
        add("POST", "/api/shutdown", lambda q, b, c: self.shutdown(), local=True)
        # Phone access
        add("GET", "/api/remote", lambda q, b, c: self.remote.status(c.device_id))
        add("POST", "/api/remote/pairing", lambda q, b, c: self.remote.start_pairing(), local=True)
        add("DELETE", "/api/remote/pairing", lambda q, b, c: self._ok(self.remote.cancel_pairing()), local=True)
        add("DELETE", "/api/remote/devices/(?P<did>[\\w-]+)", lambda q, b, c, did: self._remove_device(c, did))
        add("POST", "/api/pair", lambda q, b, c: self._pair(b, c))
        # Updates (installing is for the PC only)
        u = self.updater
        add("GET", "/api/update", lambda q, b, c: u.status(c.remote))
        add("POST", "/api/update/check", lambda q, b, c: self._update_status(u.check(), c),
            note="checked for updates")
        add("POST", "/api/update/install", lambda q, b, c: u.install(_field(b, "version")), local=True, status=202)
        add("POST", "/api/update/skip", lambda q, b, c: self._update_status(u.skip(_field(b, "version")), c),
            note=lambda b, res: f"skipped version {res['skipped']}")
        add("DELETE", "/api/update/skip", lambda q, b, c: self._update_status(u.unskip(), c),
            note="stopped skipping a version")
        add("POST", "/api/update/dismiss-result", lambda q, b, c: self._update_status(u.dismiss_result(), c))
        self.routes = r

    @staticmethod
    def _ok(_: Any = None) -> dict:
        return {"ok": True}

    @staticmethod
    def _update_status(status: dict, client: Client) -> dict:
        """The update status as this client sees it: a phone can't install."""
        return {**status, "can_install": False, "cannot_install_reason": ON_PHONE} if client.remote else status

    def _bulk(self, body: Any) -> dict:
        if not isinstance(body, dict):
            raise ApiError("Expected a JSON object")
        ids = body.get("ids")
        if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
            raise ApiError("ids must be a list of task ids")
        return self.engine.bulk(str(body.get("action")), ids)

    def _delete_task(self, tid: str) -> dict:
        self.engine.get_task(tid)  # 404 if missing
        self.engine.delete_tasks([tid])
        return {"ok": True}

    def logs(self, q: dict) -> list[dict]:
        tid = (q.get("task_id") or [""])[0]
        limit = _int(q, "limit", 500)
        snapshot = list(self.engine.bus.logs)  # copy first: monitors append from other threads
        items = [x for x in snapshot if not tid or x.get("task_id") == tid]
        return items[-limit:]

    def update_settings(self, body: Any, client: Client) -> dict:
        if not isinstance(body, dict):
            raise ApiError("Expected a JSON object")
        before = self.engine.get_settings()
        # The same coercion as Engine.update_settings: what passes here is what gets saved.
        same = {"remote_access": lambda v: switch_value("remote_access", v) == before["remote_access"],
                "remote_port": lambda v: valid_port(v) == before["remote_port"],
                "remote_tailscale_only": lambda v: (switch_value("remote_tailscale_only", v)
                                                    == before["remote_tailscale_only"])}
        changes = [k for k, is_same in same.items() if k in body and not is_same(body[k])]
        # Where quick tasks go is for the PC alone: a phone could send them (and what they
        # buy) anywhere, or make the app call any address on the PC's network.
        if client.remote and (changes or not _same_valor_url(body, before["valor_url"])):
            raise ApiError(PC_ONLY, 403)  # a phone can't turn phone access off (or move it) under itself
        if "remote_port" in changes and valid_port(body["remote_port"]) == self.remote.local_port:
            raise ApiError(f"Port {self.remote.local_port} is the dashboard's own port. Choose another port.")
        if client.remote:  # only what changes: a phone may send the PC's own values back
            refuse_this_computer(urls=[body[k] for k in ("webhook_url", "webhook_avatar_url")
                                       if k in body and str(body[k] or "").strip() != before[k]])
        after = self.engine.update_settings(body)
        if changes:  # starts, stops or moves the phone listener right away
            self.remote.apply(reconnect=after["remote_tailscale_only"] and "remote_tailscale_only" in changes)
        if "update_check" in body and after["update_check"] != before["update_check"]:
            self.updater.settings_changed()
        return after

    def _from_phone(self, client: Client, body: Any, *, task: bool | str = False, proxies: bool | str = False,
                    url: bool = False) -> Any:
        """Refuse a phone's request that would make the app fetch from, post to or connect
        through this computer's own addresses (other services may listen there). Only
        what the request sets or changes is checked, so a phone can still rename or stop a
        task the PC pointed at this computer. ``task``/``proxies``: True for a new one, or
        the id of the one being edited. Returns ``body`` for the engine."""
        if not client.remote or not isinstance(body, dict):
            return body  # the PC is trusted; the engine rejects a body that is not an object
        urls: list[str] = [str(body.get("url") or "")] if url else []
        hosts: list[str] = []
        if task:
            urls += self._task_urls(body, task if isinstance(task, str) else None)
        if proxies and isinstance(body.get("proxies"), (str, list)):
            plist = self.engine.proxy_lists.get(proxies) if isinstance(proxies, str) else None
            old = set(plist["proxies"]) if plist else set()
            hosts += [parse_proxy(line).host for line in parse_proxy_list(body["proxies"])[0] if line not in old]
        refuse_this_computer(urls, hosts)
        return body

    def _task_urls(self, body: dict, tid: str | None) -> list[str]:
        """The URLs a phone's new or edited task sets: every config field of kind url (each
        line of a multi-line one, as typed and as the store type cleans it up) and its
        webhook, leaving out the ones equal to the task's current values."""
        existing: dict = {}
        if tid:
            try:
                existing = self.engine.get_task(tid)
            except ApiError:
                return []  # the engine answers 404
        cls = self.engine.monitors.get(existing.get("type") or body.get("type") or "")
        config = body.get("config")
        old = existing.get("config") or {}
        urls = []
        if cls and isinstance(config, dict):
            for f in cls.fields:
                if f.kind != "url" or not isinstance(config.get(f.key), str):
                    continue
                for line in (ln.strip() for ln in config[f.key].splitlines() if ln.strip()):
                    try:
                        cleaned = str(cls.validate({**config, f.key: line}).get(f.key) or "")
                    except ValueError:
                        cleaned = ""  # the engine refuses it anyway
                    if old.get(f.key) not in (line, cleaned):
                        urls += [line, cleaned]
        webhook = str(body.get("webhook_url") or "").strip()
        if webhook != existing.get("webhook_url", ""):
            urls.append(webhook)
        return urls

    def _pair(self, body: Any, client: Client) -> dict:
        if not client.remote:
            raise ApiError("Pair on the phone: open the address shown on the PC there", 403)
        if not isinstance(body, dict):
            raise ApiError("Expected a JSON object")
        paired = self.remote.pair(body.get("code"), body.get("name"), client.ip)
        if paired is None:
            raise ApiError(WRONG_CODE, 403)
        device, token = paired
        client.set_cookie = device_cookie(token, https=client.https)
        return {"ok": True, "device": {"id": device["id"], "name": device["name"]}}

    def _remove_device(self, client: Client, device_id: str) -> dict:
        if client.remote and device_id != client.device_id:
            raise ApiError(PC_ONLY, 403)  # a phone may only sign itself out
        self.remote.remove_device(device_id, signed_out=client.remote)
        if client.remote:
            client.set_cookie = CLEAR_COOKIE
        return {"ok": True}

    def bootstrap(self, client: Client | None = None) -> dict:
        client = client or Client()
        e = self.engine
        return {
            "app": APP_NAME,
            "version": __version__,
            "meta": e.meta(),
            "settings": e.get_settings(),
            "discord_health": e.get_discord_health(),
            "tasks": e.list_tasks(),
            "proxy_lists": e.list_proxy_lists(),
            "alerts": e.list_alerts(100),
            "logs": list(e.bus.logs)[-400:],
            "auto_buy": e.auto_buyer.status(),
            "remote": self.remote.status(client.device_id),
            "update": self.updater.status(client.remote),
            "client": {"remote": client.remote,
                       "device": {"id": client.device["id"], "name": client.device.get("name") or "Phone"}
                       if client.device else None},
        }

    def shutdown(self) -> dict:
        if self.on_shutdown:
            threading.Timer(0.3, self.on_shutdown).start()
        return {"ok": True}

    def dispatch(self, method: str, path: str, query: dict, body: Any,
                 client: Client | None = None) -> tuple[int, Any]:
        client = client or Client()
        path_matched = False
        for route in self.routes:
            match = route.pattern.match(path)
            if not match:
                continue
            path_matched = True
            if route.method != method:
                continue
            if route.local and client.remote:
                return 403, {"error": PC_ONLY}
            groups = match.groupdict()
            try:
                subject = self._subject(groups) if client.remote and route.note else ""
                result = route.fn(query, body, client, **groups)
                if client.remote and route.note:
                    note = route.note(body, result) if callable(route.note) else route.note.format(subject)
                    name = client.device.get("name") if client.device else ""
                    self.engine.bus.log("info", f"Phone '{name or 'Phone'}': {note}")
                return route.status, result
            except ApiError as exc:
                return exc.status, {"error": str(exc)}
            except Exception as exc:
                log.exception("API error on %s %s", method, path)
                if client.remote:  # the details (file paths, ...) are for the PC's owner only
                    return 500, {"error": PHONE_INTERNAL_ERROR}
                return 500, {"error": f"Internal error: {type(exc).__name__}: {exc}"}
        if path_matched:
            return 405, {"error": "Method not allowed"}
        return 404, {"error": "Not found"}

    def _subject(self, groups: dict) -> str:
        """The name of the task or proxy list a phone's request is about (before it changes)."""
        if "tid" in groups:
            try:
                return self.engine.get_task(groups["tid"])["name"]
            except ApiError:
                return groups["tid"]
        if "pid" in groups:
            return next((p["name"] for p in self.engine.list_proxy_lists() if p["id"] == groups["pid"]),
                        groups["pid"])
        return ""


def _same_valor_url(body: dict, current: str) -> bool:
    """Whether a settings request leaves the Valor address as it is."""
    if "valor_url" not in body:
        return True
    try:
        return isinstance(body["valor_url"], str) and normalize_valor_url(body["valor_url"]) == current
    except ValueError:
        return False


def _added_tasks(body: Any, views: list[dict]) -> str:
    return f"added {views[0]['name']}" if len(views) == 1 else f"added {len(views)} tasks"


def _bulk_done(body: Any, result: dict) -> str:
    n = result["count"]
    return f"{BULK_DONE.get(body.get('action'), 'changed')} {n} task{'' if n == 1 else 's'}"


def _field(body: Any, key: str) -> Any:
    if not isinstance(body, dict):
        raise ApiError("Expected a JSON object")
    return body.get(key)


def _int(q: dict, key: str, default: int) -> int:
    try:
        return max(1, min(5000, int((q.get(key) or [default])[0])))
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{__version__}"
    protocol_version = "HTTP/1.1"
    app: App  # set on the subclass created by make_server
    allowed_hosts: set[str]  # the local listener's Host allowlist
    remote = False  # True on the phone-access listener: every request is from a phone

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the console quiet
        log.debug("%s - %s", self.address_string(), fmt % args)

    # -- helpers ---------------------------------------------------------------
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self._responded = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if not getattr(self, "_body_read", False) and (
                (self.headers.get("Content-Length") or "0").strip() != "0" or self.headers.get("Transfer-Encoding")):
            # This request's body was never read. On a kept-alive connection it would be
            # parsed as the next request, skipping the Host/Origin/X-MonitorApp checks.
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: Any, extra: dict | None = None) -> None:
        # ASCII with \u escapes: a lone surrogate from a store's data can't break the reply.
        self._send(status, json.dumps(data).encode("ascii"), "application/json; charset=utf-8", extra)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        return host in self.allowed_hosts

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if self.remote:  # must be there, and be this very page (browsers send it with every write)
            host = (self.headers.get("Host") or "").lower()
            scheme = "https" if self._peer()[1] else "http"
            return bool(origin and host) and origin.lower() == f"{scheme}://{host}"
        return not origin or urlsplit(origin).netloc.lower() in self.allowed_hosts

    def _peer(self) -> tuple[str, bool]:
        """(the phone's address, whether it came in over https). On the phone listener, a
        connection from this computer itself with X-Forwarded-For is `tailscale serve`
        passing on a request from the tailnet: its headers name the phone. Those headers
        are only believed from 127.0.0.1, which only programs on this computer can use."""
        ip = str(self.client_address[0]) if self.client_address else ""
        if self.remote and is_loopback(ip):
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if forwarded:
                return forwarded, (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
        return ip, False

    def _via_funnel(self) -> bool:
        """Whether `tailscale serve` says this request came from the public internet through
        Tailscale Funnel (it adds ``Tailscale-Funnel-Request: ?1``). Believed only where
        X-Forwarded-For is (see _peer): on the phone listener, from a loopback peer."""
        ip = str(self.client_address[0]) if self.client_address else ""
        return self.remote and is_loopback(ip) and self.headers.get("Tailscale-Funnel-Request") is not None

    def _client(self) -> Client:
        ip, https = self._peer()
        if not self.remote:
            return Client(ip=ip)
        token = token_from_cookies(self.headers.get("Cookie"))
        return Client(remote=True, device=self.app.remote.devices.authenticate(token, ip), ip=ip, https=https)

    # -- verbs -------------------------------------------------------------------
    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:  # never approve cross-origin preflights
        self._body_read = False
        self._send(403, b"", "text/plain")

    def _handle(self, method: str) -> None:
        self._body_read = False  # the handler object is reused for every request on a connection
        self._responded = False
        try:
            if not self.remote and not self._host_ok():
                self._send(403, b"Forbidden host", "text/plain")
                return
            if self.remote and not self.app.remote.request_allowed(self._peer()[0], funnel=self._via_funnel()):
                # "Tailscale only": a local program, or Tailscale Funnel passing on the internet
                self._send(403, b"Phone access is Tailscale only", "text/plain")
                return
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/api/events":
                if self.command == "HEAD":  # the stream never ends: a HEAD would hold a thread forever
                    self._json(405, {"error": "Method not allowed"}, {"Allow": "GET"})
                    return
                site = self.headers.get("Sec-Fetch-Site")
                if site is not None and site != "same-origin":
                    self._json(403, {"error": "Cross-site request refused"})
                    return
                client = self._client()
                if self.remote and client.device is None:
                    self._json(401, NOT_PAIRED)
                    return
                self._events(client)
                return
            if path.startswith("/api/"):
                self._api(method, path, parse_qs(parts.query))
                return
            if method != "GET":
                self._send(405, b"Method not allowed", "text/plain")
                return
            self._static(path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:
            log.exception("Error while handling %s %s", method, self.path)
            self.close_connection = True
            if not self._responded:
                try:
                    self._send(500, b"Internal error", "text/plain")
                except OSError:
                    pass

    def _api(self, method: str, path: str, query: dict) -> None:
        if self.headers.get("X-MonitorApp") != "1" and not (method == "GET" and path == "/api/ping"):
            self._json(403, {"error": "Missing X-MonitorApp header"})
            return
        client = self._client()
        if self.remote and client.device is None and (method, path) not in REMOTE_OPEN:
            self._json(401, NOT_PAIRED)  # the UI shows the pairing screen
            return
        body: Any = {}
        if method != "GET":
            if not self._origin_ok():
                self._json(403, {"error": "Cross-origin request refused"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or self.headers.get("Transfer-Encoding"):
                self._json(400, {"error": "Send the body with a valid Content-Length"})
                return
            if length > MAX_BODY:
                self._json(413, {"error": "Request too large"})
                return
            raw = self.rfile.read(length) if length else b""
            self._body_read = True
            if raw:
                if "application/json" not in (self.headers.get("Content-Type") or ""):
                    self._json(415, {"error": "Expected application/json"})
                    return
                try:
                    body = scrub_surrogates(json.loads(raw.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "Invalid JSON"})
                    return
            if body is None:
                body = {}
        status, data = self.app.dispatch(method, path, query, body, client)
        self._json(status, data, {"Set-Cookie": client.set_cookie} if client.set_cookie else None)

    def _static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        # Never build a file path from the request (security review: on Windows,
        # WEB_DIR / "\\\\host\\share\\x" is a network share, which resolve() would open).
        target = WEB_FILES.get(path)
        if target is None:
            # Single-page app: unknown non-file paths (/pair, /tasks) get the app shell.
            if _WEB_PATH.fullmatch(path) and "." not in path.rsplit("/", 1)[-1]:
                target = WEB_FILES.get("/index.html")
            if target is None:
                self._send(404, b"Not found", "text/plain")
                return
        try:
            data = target.read_bytes()
        except OSError:  # removed while running
            self._send(404, b"Not found", "text/plain")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml", "application/json"):
            ctype += "; charset=utf-8"
        extra = {}
        if target.name == "index.html":
            extra["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' https: http: data:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; font-src 'self' data:; frame-ancestors 'none'")
        self._send(200, data, ctype, extra)

    def _events(self, client: Client) -> None:
        bus = self.app.engine.bus
        q = bus.subscribe()
        device_id = client.device_id
        if device_id and not self.app.remote.track_stream(q, device_id):  # removed a moment ago
            bus.unsubscribe(q)
            self._json(401, NOT_PAIRED)
            return
        try:
            self._responded = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"retry: 2000\nevent: hello\ndata: {}\n\n")
            self.wfile.flush()
            while not getattr(self.server, "closing", False):
                if getattr(q, "dead", False):
                    break  # fell too far behind: close so the browser reconnects and re-syncs
                try:
                    event, data = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                if getattr(q, "dead", False):
                    break  # fell behind, or the device was removed / phone access turned off
                if event == "remote" and device_id:
                    data = {**data, "devices": [{**d, "current": d["id"] == device_id} for d in data["devices"]]}
                elif event == "update" and client.remote:
                    data = App._update_status(data, client)
                payload = json.dumps(data, separators=(",", ":"))  # ASCII: see _json
                self.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode("ascii"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            bus.unsubscribe(q)
            if device_id:
                self.app.remote.untrack_stream(q)
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # SO_REUSEADDR lets two programs share a port on Windows, so only use it elsewhere.
    allow_reuse_address = sys.platform != "win32"
    closing = False

    def __init__(self, *args: Any, **kwargs: Any):
        self._conns: set[socket.socket] = set()  # open connections, so close_connections() can end them
        self._conns_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    peer_allowed: Callable[[str], bool] | None = None  # the phone listener: RemoteAccess.peer_allowed

    def verify_request(self, request: Any, client_address: Any) -> bool:
        if self.peer_allowed is not None and not self.peer_allowed(str(client_address[0])):
            log.debug("connection from %s refused: phone access is Tailscale only", client_address[0])
            return False
        return True

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._conns_lock:
            self._conns.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request: Any) -> None:
        with self._conns_lock:
            self._conns.discard(request)
        super().shutdown_request(request)

    def close_connections(self, wait: float = 2.0) -> None:
        """End every open connection (after shutdown()): a handler waiting for the next
        request on a kept-alive connection sees it closed. Waits up to ``wait`` s for
        their threads to finish."""
        with self._conns_lock:
            conns = list(self._conns)
        for sock in conns:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._conns_lock:
                if not self._conns:
                    return
            time.sleep(0.02)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Browsers drop and reset kept-alive connections all the time (WinError 10053/10054):
        # not worth a traceback in the console window the user keeps open. Neither are the
        # connections close_connections() ends.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)) or self.closing:
            log.debug("connection from %s dropped", client_address)
            return
        log.exception("Error while handling a request from %s", client_address)


def make_server(app: App, host: str = "127.0.0.1", port: int = 8686, tries: int = 20,
                remote: bool = False) -> Server:
    """Bind to ``port``, or the next free one. ``remote=True`` makes the phone-access
    listener (remote.py starts it with host 0.0.0.0 and tries=1): every request it
    accepts is treated as coming from a phone."""
    last: OSError | None = None
    for p in range(port, port + tries):
        attrs: dict[str, Any] = {"app": app, "remote": remote,
                                 "allowed_hosts": set() if remote else {f"127.0.0.1:{p}", f"localhost:{p}",
                                                                        f"[::1]:{p}"}}
        if remote:
            attrs["timeout"] = 120  # a phone that left the network must not hold a thread forever
        handler = type("RemoteHandler" if remote else "BoundHandler", (Handler,), attrs)
        try:
            server = Server((host, p), handler)
        except OSError as exc:
            last = exc
            continue
        if remote:
            server.peer_allowed = app.remote.peer_allowed
        else:
            app.remote.local_port = p  # phone access must use another port
        return server
    if tries == 1 and last is not None:
        raise last
    raise OSError(f"No free port between {port} and {port + tries - 1}: {last}")
