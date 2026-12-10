"""Local web server: serves the UI and a small JSON API, plus a Server-Sent
Events stream for live updates. Listens on 127.0.0.1 only.

Security for a localhost app: requests must carry a Host of 127.0.0.1/localhost
(blocks DNS-rebinding), and every API request (reads too, except /api/ping) must
send the ``X-MonitorApp: 1`` header, which a web page on another origin cannot do
without a CORS preflight that this server never approves, and which a monitor
redirected here by a store never sends. Writes also need a JSON body and no
foreign Origin. The event stream (EventSource can't send headers) refuses
browsers that say the request is not same-origin.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import queue
import re
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import APP_NAME, __version__
from .engine import ApiError, Engine
from .util import scrub_surrogates

log = logging.getLogger("monitorapp.server")

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY = 2 * 1024 * 1024
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")

Route = tuple[str, re.Pattern, Callable[..., Any]]


class App:
    """Routes -> engine calls. Kept separate from the handler for testability."""

    def __init__(self, engine: Engine, on_shutdown: Callable[[], None] | None = None):
        self.engine = engine
        self.on_shutdown = on_shutdown
        e = engine
        r: list[Route] = []

        def add(method: str, pattern: str, fn: Callable[..., Any]) -> None:
            r.append((method, re.compile("^" + pattern + "$"), fn))

        add("GET", "/api/ping", lambda q, b: {"app": APP_NAME, "version": __version__})
        add("GET", "/api/bootstrap", lambda q, b: self.bootstrap())
        add("GET", "/api/meta", lambda q, b: e.meta())
        add("GET", "/api/settings", lambda q, b: e.get_settings())
        add("PUT", "/api/settings", lambda q, b: e.update_settings(b))
        add("GET", "/api/tasks", lambda q, b: e.list_tasks())
        add("POST", "/api/tasks", lambda q, b: e.create_tasks(b))
        add("POST", "/api/tasks/bulk", lambda q, b: self._bulk(b))
        add("GET", "/api/tasks/(?P<tid>[\\w-]+)", lambda q, b, tid: e.get_task(tid))
        add("PUT", "/api/tasks/(?P<tid>[\\w-]+)", lambda q, b, tid: e.update_task(tid, b))
        add("DELETE", "/api/tasks/(?P<tid>[\\w-]+)", lambda q, b, tid: self._delete_task(tid))
        add("POST", "/api/tasks/(?P<tid>[\\w-]+)/start", lambda q, b, tid: self._ok(e.start_task(tid)))
        add("POST", "/api/tasks/(?P<tid>[\\w-]+)/stop", lambda q, b, tid: self._ok(e.stop_task(tid)))
        add("POST", "/api/tasks/(?P<tid>[\\w-]+)/duplicate", lambda q, b, tid: e.duplicate_task(tid))
        add("POST", "/api/tasks/(?P<tid>[\\w-]+)/reset-state", lambda q, b, tid: e.reset_state(tid))
        add("GET", "/api/proxies", lambda q, b: e.list_proxy_lists())
        add("POST", "/api/proxies", lambda q, b: e.save_proxy_list(b))
        add("POST", "/api/proxies/test", lambda q, b: e.test_proxies(b))
        add("PUT", "/api/proxies/(?P<pid>[\\w-]+)", lambda q, b, pid: e.save_proxy_list(b, pid))
        add("DELETE", "/api/proxies/(?P<pid>[\\w-]+)", lambda q, b, pid: self._ok(e.delete_proxy_list(pid)))
        add("GET", "/api/alerts", lambda q, b: e.list_alerts(_int(q, "limit", 200)))
        add("DELETE", "/api/alerts", lambda q, b: self._ok(e.clear_alerts()))
        add("GET", "/api/logs", lambda q, b: self.logs(q))
        add("DELETE", "/api/logs", lambda q, b: self._ok(e.bus.logs.clear()))
        add("POST", "/api/webhook/test", lambda q, b: e.test_webhook(b))
        add("POST", "/api/shutdown", lambda q, b: self.shutdown())
        self.routes = r

    @staticmethod
    def _ok(_: Any = None) -> dict:
        return {"ok": True}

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

    def bootstrap(self) -> dict:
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
        }

    def shutdown(self) -> dict:
        if self.on_shutdown:
            threading.Timer(0.3, self.on_shutdown).start()
        return {"ok": True}

    def dispatch(self, method: str, path: str, query: dict, body: Any) -> tuple[int, Any]:
        path_matched = False
        for m, pattern, fn in self.routes:
            match = pattern.match(path)
            if not match:
                continue
            path_matched = True
            if m != method:
                continue
            try:
                return 200, fn(query, body, **match.groupdict())
            except ApiError as exc:
                return exc.status, {"error": str(exc)}
            except Exception as exc:
                log.exception("API error on %s %s", method, path)
                return 500, {"error": f"Internal error: {type(exc).__name__}: {exc}"}
        if path_matched:
            return 405, {"error": "Method not allowed"}
        return 404, {"error": "Not found"}


def _int(q: dict, key: str, default: int) -> int:
    try:
        return max(1, min(5000, int((q.get(key) or [default])[0])))
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{__version__}"
    protocol_version = "HTTP/1.1"
    app: App  # set on the subclass created by make_server
    allowed_hosts: set[str]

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

    def _json(self, status: int, data: Any) -> None:
        # ASCII with \u escapes: a lone surrogate from a store's data can't break the reply.
        self._send(status, json.dumps(data).encode("ascii"), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        return host in self.allowed_hosts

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
            if not self._host_ok():
                self._send(403, b"Forbidden host", "text/plain")
                return
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/api/events":
                site = self.headers.get("Sec-Fetch-Site")
                if site is not None and site != "same-origin":
                    self._json(403, {"error": "Cross-site request refused"})
                    return
                self._events()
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
        body: Any = {}
        if method != "GET":
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc.lower() not in self.allowed_hosts:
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
        status, data = self.app.dispatch(method, path, query, body)
        self._json(status, data)

    def _static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        target = (WEB_DIR / path.lstrip("/")).resolve()
        try:
            target.relative_to(WEB_DIR)
        except ValueError:
            self._send(404, b"Not found", "text/plain")
            return
        if not target.is_file():
            # Single-page app: unknown non-file paths get the app shell.
            if "." not in path.rsplit("/", 1)[-1]:
                target = WEB_DIR / "index.html"
            else:
                self._send(404, b"Not found", "text/plain")
                return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml", "application/json"):
            ctype += "; charset=utf-8"
        extra = {}
        if target.name == "index.html":
            extra["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' https: http: data:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; font-src 'self' data:; frame-ancestors 'none'")
        self._send(200, target.read_bytes(), ctype, extra)

    def _events(self) -> None:
        bus = self.app.engine.bus
        q = bus.subscribe()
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
                payload = json.dumps(data, separators=(",", ":"))  # ASCII: see _json
                self.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode("ascii"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            bus.unsubscribe(q)
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # SO_REUSEADDR lets two programs share a port on Windows, so only use it elsewhere.
    allow_reuse_address = sys.platform != "win32"
    closing = False

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Browsers drop and reset kept-alive connections all the time (WinError 10053/10054):
        # not worth a traceback in the console window the user keeps open.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            log.debug("connection from %s dropped", client_address)
            return
        log.exception("Error while handling a request from %s", client_address)


def make_server(app: App, host: str = "127.0.0.1", port: int = 8686, tries: int = 20) -> Server:
    """Bind to ``port``, or the next free one."""
    last: OSError | None = None
    for p in range(port, port + tries):
        handler = type("BoundHandler", (Handler,), {
            "app": app,
            "allowed_hosts": {f"127.0.0.1:{p}", f"localhost:{p}", f"[::1]:{p}"},
        })
        try:
            return Server((host, p), handler)
        except OSError as exc:
            last = exc
    raise OSError(f"No free port between {port} and {port + tries - 1}: {last}")
