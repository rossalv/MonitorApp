"""Shared test harness: build a MonitorContext without the engine, and run tiny
local HTTP servers that stand in for stores and Discord."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterator

from monitorapp.http import HttpClient
from monitorapp.monitors import Alert, BuyItem, MonitorContext
from monitorapp.proxies import ProxyRotator


class Captured:
    def __init__(self) -> None:
        self.alerts: list[Alert] = []
        self.buys: list[BuyItem] = []
        self.logs: list[tuple[str, str]] = []
        self.status: str = ""
        self.dirty = 0

    def kinds(self) -> list[str]:
        return [a.kind for a in self.alerts]

    def clear(self) -> None:
        self.alerts.clear()
        self.logs.clear()


def make_ctx(config: dict, state: dict | None = None, *, prefer: str = "urllib",
             proxies: list[str] | None = None, task_id: str = "t_test") -> tuple[MonitorContext, Captured]:
    """A context like the engine builds. ``prefer="urllib"`` keeps tests independent
    of curl_cffi; pass ``"curl_cffi"`` to exercise it."""
    cap = Captured()
    ctx = MonitorContext(
        task_id=task_id, task_name="Test task", config=config, state=state if state is not None else {},
        http=HttpClient(rotator=ProxyRotator(proxies or []), prefer=prefer, timeout=5),
        stop_event=threading.Event(),
        _log=lambda level, msg: cap.logs.append((level, msg)),
        _alert=cap.alerts.append,
        _auto_buy=cap.buys.append,
        _mark_dirty=lambda: setattr(cap, "dirty", cap.dirty + 1),
        _set_status=lambda text: setattr(cap, "status", text),
    )
    return ctx, cap


Route = Callable[[BaseHTTPRequestHandler], tuple[int, dict, bytes] | None]


@contextmanager
def serve(routes: dict[str, Route] | Callable[[BaseHTTPRequestHandler], tuple[int, dict, bytes]]) -> Iterator[str]:
    """Run a throwaway HTTP server. ``routes`` maps a path (without query string)
    to a function returning (status, headers, body), or is one function for all paths.
    Yields the base URL, e.g. ``http://127.0.0.1:54321``. Every request is recorded
    in ``serve.requests`` style on the returned server via ``handler.server.hits``."""

    class H(BaseHTTPRequestHandler):
        def _go(self) -> None:
            path = self.path.split("?", 1)[0]
            self.server.hits.append((self.command, self.path, dict(self.headers)))  # type: ignore[attr-defined]
            fn = routes if callable(routes) else routes.get(path)
            if fn is None:
                status, headers, body = 404, {"Content-Type": "text/plain"}, b"not found"
            else:
                status, headers, body = fn(self)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _go

        def log_message(self, *args) -> None:  # quiet
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.hits = []  # type: ignore[attr-defined]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        serve.last = srv  # type: ignore[attr-defined]
        yield base
    finally:
        srv.shutdown()
        srv.server_close()


def json_response(data, status: int = 200, headers: dict | None = None) -> tuple[int, dict, bytes]:
    return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(data).encode()


def html_response(text: str, status: int = 200) -> tuple[int, dict, bytes]:
    return status, {"Content-Type": "text/html; charset=utf-8"}, text.encode()
