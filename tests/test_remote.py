"""Phone access: the remote listener, pairing, paired devices and what a phone may do.

Everything runs on real sockets. A request to the remote port is remote even from
127.0.0.1 (trust comes from the listener), so most tests act as a phone through it."""

from __future__ import annotations

import hashlib
import http.client
import json
import queue
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from monitorapp import app as app_mod
from monitorapp import remote as remote_mod
from monitorapp.remote import COOKIE_MAX_AGE, PC_ONLY, Devices, local_addresses, normalize_code
from monitorapp.server import App, make_server
from monitorapp.storage import DEFAULT_SETTINGS, Storage
from tests.test_core import (MUTATE, WINDOWS_PATH_TRICKS, add, assert_never_touched, call,  # noqa: F401
                             closed_port, data_dir, dummy, eng, make_engine, task_logs, wait_for)

NOT_PAIRED = {"error": "not_paired"}
WRONG = {"error": "Wrong or expired code"}
FORBIDDEN = {"error": PC_ONLY}


class Phone:
    """A browser on a phone: talks to the remote listener and keeps the device cookie."""

    def __init__(self, port: int, addr: str = "127.0.0.1", host: str | None = None, forwarded: dict | None = None):
        self.port, self.addr = port, addr
        self.host = host or f"{addr}:{port}"
        self.token = ""
        # As if `tailscale serve` passed the request on: X-Forwarded-For / -Proto on every request.
        self.forwarded = forwarded or {}
        self.scheme = "https" if self.forwarded.get("X-Forwarded-Proto") == "https" else "http"

    def call(self, method: str, path: str, body=None, *, origin: bool = True, app_header: bool = True,
             extra: dict | None = None) -> tuple[int, dict, bytes]:
        headers = {"Host": self.host, "Connection": "close", **self.forwarded}
        if app_header:
            headers["X-MonitorApp"] = "1"
        if method != "GET":
            headers["Content-Type"] = "application/json"
            if origin:
                headers["Origin"] = f"{self.scheme}://{self.host}"
        if self.token:
            headers["Cookie"] = f"theme=dark; monitorapp_device={self.token}"
        conn = http.client.HTTPConnection(self.addr, self.port, timeout=5)
        try:
            data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
            conn.request(method, path, body=data, headers={**headers, **(extra or {})})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def json(self, method: str, path: str, body=None, **kw) -> tuple[int, object]:
        status, _, raw = self.call(method, path, body, **kw)
        return status, json.loads(raw)

    def pair(self, code: str, name: str = "Pixel 7") -> tuple[int, dict, object]:
        status, headers, raw = self.call("POST", "/api/pair", {"code": code, "name": name})
        if status == 200:
            self.token = headers["set-cookie"].split(";")[0].split("=", 1)[1]
        return status, headers, json.loads(raw)


def local_json(port: int, method: str, path: str, body=None) -> tuple[int, object]:
    status, _, raw = call(port, method, path, body, MUTATE if method != "GET" else None)
    return status, json.loads(raw)


def start_local(app: App):
    srv = make_server(app, port=closed_port())
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv


def stop_server(srv) -> None:
    srv.closing = True
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def addresses(monkeypatch):
    """A PC with a LAN and a Tailscale address (whatever this machine really has)."""
    monkeypatch.setattr(remote_mod, "_candidate_ips", lambda: ["192.168.1.20", "100.101.102.103"])
    monkeypatch.setattr(remote_mod, "tailscale_serve_urls", lambda port: [])  # no `tailscale serve` here


@pytest.fixture
def pc(eng, addresses):
    """MonitorApp with phone access on: .local / .port are the dashboard's and the phones' ports."""
    shutdowns: list[bool] = []
    app = App(eng, on_shutdown=lambda: shutdowns.append(True))
    srv = start_local(app)
    ns = SimpleNamespace(eng=eng, app=app, local=srv.server_address[1], port=closed_port(), shutdowns=shutdowns)
    status, settings = local_json(ns.local, "PUT", "/api/settings", {"remote_access": True, "remote_port": ns.port})
    assert status == 200 and (settings["remote_access"], settings["remote_port"]) == (True, ns.port)
    yield ns
    app.remote.close()
    stop_server(srv)


def paired(pc, name: str = "Pixel 7", **kw) -> Phone:
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    phone = Phone(pc.port, **kw)
    status, _, body = phone.pair(code, name)
    assert status == 200, body
    return phone


def open_stream(phone: Phone, extra: str = ""):
    """Open /api/events as the phone: (socket, status line, next_event)."""
    sock = socket.create_connection((phone.addr, phone.port), timeout=5)
    cookie = f"Cookie: monitorapp_device={phone.token}\r\n" if phone.token else ""
    sock.sendall(f"GET /api/events HTTP/1.1\r\nHost: {phone.host}\r\n{cookie}{extra}\r\n".encode())
    stream = sock.makefile("rb")
    status = stream.readline()
    while stream.readline().strip():
        pass

    def next_event() -> tuple[str, object]:
        event = data = ""
        while True:
            raw = stream.readline()
            if not raw:
                raise EOFError("the server closed the event stream")
            line = raw.decode().rstrip("\n")
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
            elif line == "" and event:
                return event, json.loads(data)

    return sock, status, next_event


def closed_soon(next_event, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            next_event()
        except (EOFError, OSError):
            return True
    return False


def refused(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return True
    return False


# =====================================================================================
# off by default
# =====================================================================================
def test_phone_access_is_off_by_default_and_listens_nowhere(eng, addresses):
    app = App(eng)
    srv = start_local(app)
    try:
        port = srv.server_address[1]
        status, data = local_json(port, "GET", "/api/remote")
        assert status == 200 and data == {
            "enabled": False, "listening": False, "port": 8676, "error": "", "tailscale_only": False,
            "addresses": [{"kind": "lan", "address": "192.168.1.20", "url": "http://192.168.1.20:8676/"},
                          {"kind": "tailscale", "address": "100.101.102.103", "url": "http://100.101.102.103:8676/"}],
            "devices": [], "pairing": {"active": False, "expires_at": None}}
        app.remote.apply()
        assert app.remote._server is None and app.remote.local_port == port
        assert (DEFAULT_SETTINGS["remote_access"], DEFAULT_SETTINGS["remote_port"]) == (False, 8676)
        # A new port while it is off: the status follows, nothing is bound.
        q = eng.bus.subscribe()
        new_port = closed_port()
        assert local_json(port, "PUT", "/api/settings", {"remote_port": new_port})[0] == 200
        remote_events = [d for e, d in [q.get(timeout=1) for _ in range(q.qsize())] if e == "remote"]
        assert [(d["port"], d["listening"]) for d in remote_events] == [(new_port, False)]
        assert app.remote._server is None and refused(new_port)
    finally:
        stop_server(srv)


def test_local_addresses_are_lan_first_then_tailscale(monkeypatch):
    monkeypatch.setattr(remote_mod, "_candidate_ips", lambda: [
        "100.101.102.103", "8.8.8.8", "127.0.0.1", "127.0.1.1", "169.254.10.1", "192.168.1.20", "10.0.0.5",
        "172.20.1.2", "192.168.1.20", "172.32.0.1", "100.128.0.1", "not an ip"])
    assert local_addresses(9000) == [
        {"kind": "lan", "address": "192.168.1.20", "url": "http://192.168.1.20:9000/"},
        {"kind": "lan", "address": "10.0.0.5", "url": "http://10.0.0.5:9000/"},
        {"kind": "lan", "address": "172.20.1.2", "url": "http://172.20.1.2:9000/"},
        {"kind": "tailscale", "address": "100.101.102.103", "url": "http://100.101.102.103:9000/"}]
    monkeypatch.undo()
    for entry in local_addresses(9000):  # the real thing: never sends anything, never fails
        assert entry["kind"] in ("lan", "tailscale")


# =====================================================================================
# an unpaired phone
# =====================================================================================
def test_an_unpaired_phone_gets_the_ui_but_no_api_even_from_127_0_0_1(pc):
    add(pc.eng, "a")
    phone = Phone(pc.port)  # 127.0.0.1, but through the phone listener: remote all the same
    for path in ("/", "/index.html", "/pair?code=ABCD2345", "/tasks"):
        status, headers, body = phone.call("GET", path)
        assert status == 200 and body.lstrip().lower().startswith(b"<!doctype html")
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert phone.call("GET", "/js/app.js")[0] == 200
    assert phone.call("GET", "/manifest.json")[0] == 200
    status, data = phone.json("GET", "/api/ping", app_header=False)
    assert status == 200 and data["app"] == "MonitorApp"
    for path in ("/api/bootstrap", "/api/tasks", "/api/settings", "/api/remote", "/api/logs", "/api/alerts",
                 "/api/meta", "/api/nope"):
        status, headers, body = phone.call("GET", path)
        assert (status, json.loads(body)) == (401, NOT_PAIRED), path
        assert headers["cache-control"] == "no-store"
    for method, path in (("POST", "/api/tasks"), ("PUT", "/api/settings"), ("POST", "/api/shutdown"),
                         ("DELETE", "/api/alerts"), ("POST", "/api/remote/pairing")):
        assert phone.json(method, path, {"type": "dummy_test", "config": {"url": "b"}}) == (401, NOT_PAIRED)
    assert [t["target"] for t in pc.eng.list_tasks()] == ["a"] and pc.shutdowns == []
    phone.token = "not-a-real-token"
    assert phone.json("GET", "/api/bootstrap") == (401, NOT_PAIRED)
    sock, status_line, _ = open_stream(phone)
    sock.close()
    assert status_line.startswith(b"HTTP/1.1 401")


def test_the_phone_listener_never_builds_a_file_path_from_the_request(pc):
    """Security review: the UI files are served to anyone on the network, and on Windows
    WEB_DIR / "\\\\host\\share\\x" is a network share that resolve() would open."""
    phone = Phone(pc.port)
    for path in WINDOWS_PATH_TRICKS:
        assert assert_never_touched(lambda: phone.call("GET", path)) == (404, b"Not found"), path
    assert phone.call("GET", "/pair?code=ABCD2345")[0] == 200


def test_the_phone_listener_does_not_check_the_host_but_the_dashboard_does(pc):
    phone = paired(pc)
    phone.host = f"my-pc.tail1234.ts.net:{pc.port}"  # Tailscale MagicDNS name
    assert phone.call("GET", "/")[0] == 200
    assert phone.json("POST", "/api/tasks", {"type": "dummy_test", "config": {"url": "a"}})[0] == 200
    status, _, body = call(pc.local, "GET", "/api/bootstrap", headers={"Host": f"my-pc.tail1234.ts.net:{pc.local}"})
    assert status == 403 and body == b"Forbidden host"


# =====================================================================================
# pairing
# =====================================================================================
def test_pairing_a_phone(pc, data_dir):
    q = pc.eng.bus.subscribe()
    status, started = local_json(pc.local, "POST", "/api/remote/pairing")
    assert status == 200 and set(started) == {"code", "expires_at", "urls"}
    code = started["code"]
    assert len(code) == 8 and set(code) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    assert abs(started["expires_at"] - (time.time() * 1000 + 600_000)) < 5000
    assert started["urls"] == [f"http://192.168.1.20:{pc.port}/pair?code={code}",
                               f"http://100.101.102.103:{pc.port}/pair?code={code}"]
    status, data = local_json(pc.local, "GET", "/api/remote")
    assert data["pairing"] == {"active": True, "expires_at": started["expires_at"]}
    # The code is shown on the PC only: never in a status, the bootstrap, the logs or an event.
    for path in ("/api/remote", "/api/bootstrap", "/api/logs"):
        assert code.encode() not in call(pc.local, "GET", path)[2]
    phone = Phone(pc.port)
    # Typed on the phone: any case, with spaces or a dash, O/I/L for 0/1.
    typed = f" {code[:4].lower()} - {code[4:].lower()} ".replace("0", "o").replace("1", "l")
    status, headers, body = phone.pair(typed, "  Pixel\t7  ")
    assert status == 200 and body == {"ok": True, "device": {"id": body["device"]["id"], "name": "Pixel 7"}}
    cookie = headers["set-cookie"]
    assert cookie == f"monitorapp_device={phone.token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={COOKIE_MAX_AGE}"
    assert COOKIE_MAX_AGE == 34_560_000 and "secure" not in cookie.lower() and len(phone.token) >= 43
    saved = json.loads((data_dir / "devices.json").read_text("utf-8"))
    assert [set(d) for d in saved] == [{"id", "name", "token_hash", "created_at", "last_seen", "last_ip"}]
    assert saved[0]["token_hash"] == hashlib.sha256(phone.token.encode()).hexdigest()
    assert saved[0]["last_ip"] == "127.0.0.1" and phone.token not in json.dumps(saved)
    assert "Paired a new phone: 'Pixel 7' (127.0.0.1)" in task_logs(pc.eng)
    # The phone is in.
    status, boot = phone.json("GET", "/api/bootstrap")
    assert status == 200 and boot["client"] == {"remote": True, "device": body["device"]}
    assert boot["remote"]["devices"][0]["current"] is True and boot["remote"]["listening"] is True
    assert local_json(pc.local, "GET", "/api/bootstrap")[1]["remote"]["devices"][0]["current"] is False
    assert all(code not in json.dumps(data) for _, data in [q.get(timeout=1) for _ in range(q.qsize())])
    # Single use: the code is gone.
    assert local_json(pc.local, "GET", "/api/remote")[1]["pairing"] == {"active": False, "expires_at": None}
    assert Phone(pc.port).pair(code)[0::2] == (403, WRONG)


def wrong_code(code: str) -> str:
    return "".join("A" if c != "A" else "B" for c in code)


def test_five_wrong_codes_from_one_address_block_that_address(pc):
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    phone = Phone(pc.port)
    for _ in range(4):
        assert phone.pair(wrong_code(code))[0::2] == (403, WRONG)
    assert phone.pair("")[0::2] == (403, WRONG)  # the fifth
    assert phone.pair(code)[0::2] == (403, WRONG)  # too late for this address, even with the right code
    assert local_json(pc.local, "GET", "/api/remote")[1]["pairing"]["active"] is True  # but not cancelled
    logs = task_logs(pc.eng, level="warning")
    assert "Wrong pairing code from 127.0.0.1 (4 tries left)" in logs
    assert "Wrong pairing code from 127.0.0.1 (1 try left)" in logs
    assert sum(m.startswith("Wrong pairing code from 127.0.0.1") for m in logs) == 5  # not 6: blocked is quiet
    assert any(m.startswith("Wrong pairing code from 127.0.0.1: 5 wrong codes, so it can't try again") for m in logs)
    assert local_json(pc.local, "GET", "/api/remote")[1]["devices"] == []
    # A new code on the PC starts the count again.
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    assert phone.pair(code)[0] == 200


def test_a_device_flooding_wrong_codes_cannot_stop_the_owner_from_pairing(pc):
    """Security review: wrong codes used to be counted for everyone together, so any
    device on the network could cancel each new code within a second by sending five
    wrong ones, and no phone could ever pair. Now that only blocks the sender."""
    remote = pc.app.remote
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    attacker = Phone(pc.port)  # over the wire, from 127.0.0.1
    for _ in range(20):
        assert attacker.pair(wrong_code(code))[0::2] == (403, WRONG)
    assert attacker.pair(code)[0::2] == (403, WRONG)
    # The owner's phone, at another address, pairs with the same code.
    paired_now = remote.pair(code, "Owner phone", "192.168.1.30")
    assert paired_now is not None
    owner = Phone(pc.port)
    owner.token = paired_now[1]
    status, boot = owner.json("GET", "/api/bootstrap")
    assert status == 200 and boot["client"]["device"]["name"] == "Owner phone"
    logs = task_logs(pc.eng, level="warning")
    assert sum("from 127.0.0.1" in m for m in logs) == 5 and not any("cancelled" in m for m in logs)


def test_a_hundred_wrong_codes_in_all_cancel_the_pairing(pc):
    remote = pc.app.remote
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    for i in range(remote_mod.MAX_PAIRING_GUESSES // remote_mod.MAX_PAIRING_FAILURES):
        for _ in range(remote_mod.MAX_PAIRING_FAILURES):
            assert remote.pair(wrong_code(code), "x", f"10.0.0.{i + 1}") is None
    assert remote_mod.MAX_PAIRING_GUESSES == 100
    assert local_json(pc.local, "GET", "/api/remote")[1]["pairing"]["active"] is False
    assert Phone(pc.port).pair(code)[0::2] == (403, WRONG)  # it was cancelled
    assert any(m.startswith("Pairing cancelled after 100 wrong codes from 20 addresses (the last from 10.0.0.20)")
               for m in task_logs(pc.eng, level="warning"))


def test_a_pairing_code_expires_after_ten_minutes(pc, monkeypatch):
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    monkeypatch.setattr(remote_mod, "now_ms", lambda: int(time.time() * 1000) + 600_001)
    assert Phone(pc.port).pair(code)[0::2] == (403, WRONG)
    monkeypatch.undo()
    # The timer ends it on time too, and tells every open dashboard.
    monkeypatch.setattr(remote_mod, "PAIRING_TTL_S", 0.2)
    q = pc.eng.bus.subscribe()
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    wait_for(lambda: "The pairing code expired. Start again on the PC to pair a phone." in task_logs(pc.eng))
    events = [q.get(timeout=1) for _ in range(q.qsize())]
    assert [d["pairing"]["active"] for e, d in events if e == "remote"] == [True, False]
    assert Phone(pc.port).pair(code)[0::2] == (403, WRONG)


def test_a_new_code_replaces_the_old_one_and_the_pc_can_cancel_it(pc):
    first = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    second = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    assert Phone(pc.port).pair(first)[0::2] == (403, WRONG)
    assert local_json(pc.local, "DELETE", "/api/remote/pairing") == (200, {"ok": True})
    assert Phone(pc.port).pair(second)[0::2] == (403, WRONG)
    assert "Pairing cancelled" in task_logs(pc.eng)
    third = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    assert Phone(pc.port).pair(third)[0] == 200


def test_pairing_needs_the_app_header_and_the_pages_own_origin(pc):
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    phone = Phone(pc.port)
    body = {"code": code, "name": "x"}
    assert phone.json("POST", "/api/pair", body, app_header=False)[0] == 403
    assert phone.json("POST", "/api/pair", body, origin=False)[0] == 403
    assert phone.json("POST", "/api/pair", body, extra={"Origin": "http://evil.test"})[0] == 403
    assert local_json(pc.local, "POST", "/api/pair", body)[0] == 403  # the PC doesn't pair with itself
    assert phone.pair(code)[0] == 200  # none of that used the code up


# =====================================================================================
# what a paired phone may do
# =====================================================================================
def test_a_phone_manages_tasks_and_every_change_is_logged_with_its_name(pc):
    phone = paired(pc)
    status, views = phone.json("POST", "/api/tasks", {"type": "dummy_test", "config": {"url": "a"}})
    assert status == 200
    tid = views[0]["id"]
    assert phone.json("POST", f"/api/tasks/{tid}/start") == (200, {"ok": True})
    wait_for(lambda: pc.eng.get_task(tid)["checks"] >= 1)
    assert phone.json("POST", f"/api/tasks/{tid}/stop") == (200, {"ok": True})
    assert phone.json("PUT", f"/api/tasks/{tid}", {"name": "Mine"})[1]["name"] == "Mine"
    copy_id = phone.json("POST", f"/api/tasks/{tid}/duplicate")[1]["id"]
    assert phone.json("POST", "/api/tasks/bulk", {"action": "start", "ids": [copy_id]})[0] == 200
    assert phone.json("DELETE", f"/api/tasks/{tid}") == (200, {"ok": True})
    assert phone.json("PUT", "/api/settings", {"theme": "dark", "webhook_username": "Bot"})[1]["theme"] == "dark"
    pid = phone.json("POST", "/api/proxies", {"name": "Resi", "proxies": "1.2.3.4:80"})[1]["id"]
    assert phone.json("DELETE", f"/api/proxies/{pid}") == (200, {"ok": True})
    assert phone.json("DELETE", "/api/alerts") == (200, {"ok": True})
    assert [t["name"] for t in phone.json("GET", "/api/tasks")[1]] == ["Mine (copy)"]
    notes = [m for m in task_logs(pc.eng) if m.startswith("Phone '")]
    assert notes == ["Phone 'Pixel 7': added Dummy · a", "Phone 'Pixel 7': started Dummy · a",
                     "Phone 'Pixel 7': stopped Dummy · a", "Phone 'Pixel 7': edited Dummy · a",
                     "Phone 'Pixel 7': duplicated Mine", "Phone 'Pixel 7': started 1 task",
                     "Phone 'Pixel 7': deleted Mine", "Phone 'Pixel 7': changed settings",
                     "Phone 'Pixel 7': added proxy list Resi", "Phone 'Pixel 7': deleted proxy list Resi",
                     "Phone 'Pixel 7': cleared Activity"]
    add(pc.eng, "from-the-pc")  # the PC's own changes aren't attributed to anyone
    call(pc.local, "POST", f"/api/tasks/{copy_id}/stop", None, MUTATE)
    assert len([m for m in task_logs(pc.eng) if m.startswith("Phone '")]) == len(notes)


def test_some_things_can_only_be_done_on_the_pc(pc):
    phone, other = paired(pc), paired(pc, "Galaxy")
    other_id = phone.json("GET", "/api/remote")[1]["devices"][1]["id"]
    assert phone.json("POST", "/api/remote/pairing") == (403, FORBIDDEN)
    assert phone.json("DELETE", "/api/remote/pairing") == (403, FORBIDDEN)
    assert phone.json("POST", "/api/shutdown") == (403, FORBIDDEN)
    assert phone.json("DELETE", f"/api/remote/devices/{other_id}") == (403, FORBIDDEN)
    assert phone.json("DELETE", "/api/remote/devices/d_missing") == (403, FORBIDDEN)
    assert phone.json("PUT", "/api/settings", {"remote_access": False}) == (403, FORBIDDEN)
    assert phone.json("PUT", "/api/settings", {"remote_port": pc.port + 1, "theme": "dark"}) == (403, FORBIDDEN)
    assert phone.json("PUT", "/api/settings", {"remote_tailscale_only": True}) == (403, FORBIDDEN)
    assert pc.eng.get_settings()["theme"] == "system"
    # Sending the current values back (a whole settings form) is fine.
    status, settings = phone.json("PUT", "/api/settings", {"remote_access": True, "remote_port": str(pc.port),
                                                           "theme": "dark"})
    assert status == 200 and settings["theme"] == "dark" and settings["remote_port"] == pc.port
    assert other.json("GET", "/api/tasks")[0] == 200 and pc.shutdowns == []
    assert len(local_json(pc.local, "GET", "/api/remote")[1]["devices"]) == 2


def test_a_phone_cannot_slip_a_pc_only_switch_past_the_check_as_a_string(pc):
    phone = paired(pc)
    for value in ("false", "", 0.0, None):
        status, data = phone.json("PUT", "/api/settings", {"remote_access": value, "theme": "dark"})
        assert (status, data) == (400, {"error": "Phone access must be true or false"})
        status, data = phone.json("PUT", "/api/settings", {"remote_tailscale_only": value, "theme": "dark"})
        assert (status, data) == (400, {"error": "Tailscale only must be true or false"})
    settings = pc.eng.get_settings()
    assert (settings["remote_access"], settings["remote_tailscale_only"], settings["theme"]) == (True, False, "system")
    assert pc.app.remote._server is not None
    # The current values sent back as real booleans are still fine.
    status, data = phone.json("PUT", "/api/settings", {"remote_access": True, "remote_tailscale_only": False,
                                                       "sound": True})
    assert status == 200 and (data["remote_access"], data["remote_tailscale_only"], data["sound"]) == (True, False, True)
    assert phone.json("PUT", "/api/settings", {"remote_access": False}) == (403, FORBIDDEN)
    assert phone.json("GET", "/api/tasks")[0] == 200


def test_a_phone_gets_a_plain_message_for_an_internal_error_and_the_pc_the_details(pc, monkeypatch, caplog):
    phone = paired(pc)

    def broken() -> list:
        raise RuntimeError("disk full at C:\\Users\\me\\MonitorApp\\data")

    monkeypatch.setattr(pc.eng, "list_tasks", broken)
    status, data = phone.json("GET", "/api/tasks")
    assert (status, data) == (500, {"error": "Something went wrong. Details are in the log on the computer."})
    assert local_json(pc.local, "GET", "/api/tasks") == (
        500, {"error": "Internal error: RuntimeError: disk full at C:\\Users\\me\\MonitorApp\\data"})
    logged = [r for r in caplog.records if r.name == "monitorapp.server" and r.exc_info]
    assert len(logged) == 2 and all("GET /api/tasks" in r.getMessage() for r in logged)


HERE = {"error": "A phone can't point MonitorApp at this computer's own addresses. Do this on the computer."}


@pytest.fixture
def public_dns(monkeypatch):
    """shop.example resolves to a public address; every other name resolves as usual."""
    real = socket.getaddrinfo

    def fake(host, *args, **kwargs):
        if host == "shop.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        if host == "sneaky.example":  # a public-looking name that points at this computer
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def page_task(url: str) -> dict:
    return {"type": "page", "config": {"url": url, "mode": "appears", "text": "Add to cart"}}


def test_a_phone_cannot_point_a_page_task_at_this_computer(pc, public_dns):
    phone = paired(pc)
    port = closed_port()
    for url in (f"http://127.0.0.1:{port}/", "http://localhost/", "localhost:9120", "http://[::1]/",
                "http://0.0.0.0/", "http://169.254.169.254/latest/", "http://192.168.1.20/",  # the PC's LAN address
                "http://2130706433/", "http://sneaky.example/", f"https://shop.example/\nhttp://127.0.0.1:{port}/"):
        assert phone.json("POST", "/api/tasks", page_task(url)) == (400, HERE), url
    assert phone.json("POST", "/api/tasks", {**page_task("https://shop.example/"),
                                             "webhook_url": "http://127.0.0.1:9120/hook"}) == (400, HERE)
    assert pc.eng.list_tasks() == []
    # A public store is fine, and so is a name that can't be looked up (nothing is refused for that).
    for url in ("https://shop.example/item", "https://no-such-host.invalid/"):
        status, views = phone.json("POST", "/api/tasks", page_task(url))
        assert status == 200 and views[0]["config"]["url"] == url
    # The PC itself is trusted: it may watch a page on this computer.
    status, views = local_json(pc.local, "POST", "/api/tasks", page_task(f"http://127.0.0.1:{port}/"))
    assert status == 200 and views[0]["config"]["url"] == f"http://127.0.0.1:{port}/"


def test_a_phone_can_still_rename_and_stop_a_pcs_task_on_this_computer(pc):
    phone = paired(pc)
    tid = local_json(pc.local, "POST", "/api/tasks", {**page_task("http://localhost:9/"),
                                                     "webhook_url": "http://127.0.0.1:9/hook"})[1][0]["id"]
    view = phone.json("GET", f"/api/tasks/{tid}")[1]
    # The edit form sends the whole task back, unchanged URLs included.
    status, edited = phone.json("PUT", f"/api/tasks/{tid}", {"name": "Mine", "config": view["config"],
                                                            "webhook_url": view["webhook_url"]})
    assert status == 200 and edited["name"] == "Mine"
    assert phone.json("POST", f"/api/tasks/{tid}/stop") == (200, {"ok": True})
    # Changing the URL to another address on this computer is refused.
    assert phone.json("PUT", f"/api/tasks/{tid}", {"config": {**view["config"], "url": "http://localhost:8/"}}) \
        == (400, HERE)
    assert phone.json("PUT", f"/api/tasks/{tid}", {"webhook_url": "http://localhost:8/hook"}) == (400, HERE)
    assert pc.eng.get_task(tid)["config"]["url"] == "http://localhost:9/"


def test_a_phone_cannot_send_webhooks_or_proxies_to_this_computer(pc):
    phone = paired(pc)
    port = closed_port()
    assert phone.json("POST", "/api/webhook/test", {"url": f"http://127.0.0.1:{port}/hook"}) == (400, HERE)
    assert phone.json("PUT", "/api/settings", {"webhook_url": f"http://127.0.0.1:{port}/hook"}) == (400, HERE)
    assert phone.json("PUT", "/api/settings", {"webhook_avatar_url": "http://localhost/a.png"}) == (400, HERE)
    assert pc.eng.get_settings()["webhook_url"] == ""
    assert phone.json("POST", "/api/proxies", {"name": "Here", "proxies": "1.2.3.4:80\n127.0.0.1:8080"}) \
        == (400, HERE)
    assert phone.json("POST", "/api/proxies", {"proxies": "http://user:pw@localhost:3128"}) == (400, HERE)
    assert pc.eng.list_proxy_lists() == []
    assert phone.json("POST", "/api/proxies/test", {"proxies": "127.0.0.1:8080"}) == (400, HERE)
    assert phone.json("POST", "/api/proxies/test", {"proxies": "1.2.3.4:80", "url": "http://localhost/"}) \
        == (400, HERE)
    pid = phone.json("POST", "/api/proxies", {"name": "Resi", "proxies": "1.2.3.4:80"})[1]["id"]
    assert phone.json("PUT", f"/api/proxies/{pid}", {"proxies": "1.2.3.4:80\n[::1]:8080"}) == (400, HERE)
    # A proxy list the PC made with a proxy on this computer can still be renamed from a phone.
    local = local_json(pc.local, "POST", "/api/proxies", {"name": "Local", "proxies": "127.0.0.1:8080"})[1]
    status, renamed = phone.json("PUT", f"/api/proxies/{local['id']}", {"name": "Mine", "proxies": "127.0.0.1:8080"})
    assert status == 200 and renamed["name"] == "Mine"
    # The PC can do all of it.
    assert local_json(pc.local, "PUT", "/api/settings", {"webhook_url": "http://127.0.0.1:9/hook"})[0] == 200
    # ...and a phone saving the settings form back with the PC's webhook in it is fine.
    assert phone.json("PUT", "/api/settings", {"webhook_url": "http://127.0.0.1:9/hook", "theme": "dark"})[0] == 200


def test_a_phone_can_sign_itself_out(pc):
    phone = paired(pc)
    me = phone.json("GET", "/api/bootstrap")[1]["client"]["device"]["id"]
    status, headers, body = phone.call("DELETE", f"/api/remote/devices/{me}")
    assert (status, json.loads(body)) == (200, {"ok": True})
    assert headers["set-cookie"] == "monitorapp_device=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
    assert phone.json("GET", "/api/tasks") == (401, NOT_PAIRED)
    assert local_json(pc.local, "GET", "/api/remote")[1]["devices"] == []
    assert "Phone 'Pixel 7' signed out" in task_logs(pc.eng)


def test_removing_a_device_on_the_pc_locks_it_out_and_closes_its_event_stream(pc):
    phone, other = paired(pc), paired(pc, "Galaxy")
    sock, status, next_event = open_stream(phone)
    other_sock, other_status, other_next = open_stream(other)
    with sock, other_sock:
        assert status.startswith(b"HTTP/1.1 200") and other_status.startswith(b"HTTP/1.1 200")
        assert next_event()[0] == "hello" and other_next()[0] == "hello"
        devices = local_json(pc.local, "GET", "/api/remote")[1]["devices"]
        assert [d["name"] for d in devices] == ["Pixel 7", "Galaxy"] and not any(d["current"] for d in devices)
        assert local_json(pc.local, "DELETE", f"/api/remote/devices/{devices[0]['id']}") == (200, {"ok": True})
        assert closed_soon(next_event)
        assert phone.json("GET", "/api/bootstrap") == (401, NOT_PAIRED)
        # The other phone stays connected, and its "remote" event marks itself as current.
        while (event := other_next())[0] != "remote":
            pass
        assert [(d["name"], d["current"]) for d in event[1]["devices"]] == [("Galaxy", True)]
    assert "Removed phone 'Pixel 7'" in task_logs(pc.eng)
    assert local_json(pc.local, "DELETE", f"/api/remote/devices/{devices[0]['id']}")[0] == 404
    wait_for(lambda: devices[0]["id"] not in pc.app.remote._streams.values())


def test_the_phones_event_stream_is_refused_cross_site(pc):
    phone = paired(pc)
    sock, status, _ = open_stream(phone, "Sec-Fetch-Site: cross-site\r\n")
    sock.close()
    assert status.startswith(b"HTTP/1.1 403")


def test_a_phones_writes_need_the_header_and_the_pages_own_origin(pc):
    phone = paired(pc)
    task = {"type": "dummy_test", "config": {"url": "a"}}
    assert phone.json("GET", "/api/tasks", app_header=False) == (403, {"error": "Missing X-MonitorApp header"})
    assert phone.json("POST", "/api/tasks", task, app_header=False)[0] == 403
    refused_origin = (403, {"error": "Cross-origin request refused"})
    assert phone.json("POST", "/api/tasks", task, origin=False) == refused_origin
    for origin in ("http://evil.test", "null", f"https://{phone.host}", f"http://localhost:{pc.port}",
                   f"http://127.0.0.1:{pc.local}"):
        assert phone.json("POST", "/api/tasks", task, extra={"Origin": origin}) == refused_origin, origin
    assert pc.eng.list_tasks() == []
    assert phone.json("POST", "/api/tasks", task, extra={"Origin": f"HTTP://{phone.host.upper()}"})[0] == 200


# =====================================================================================
# the listener's life
# =====================================================================================
def test_turning_phone_access_off_disconnects_phones_but_keeps_them_paired(pc):
    phone = paired(pc)
    server = pc.app.remote._server
    sock, _, next_event = open_stream(phone)
    kept = http.client.HTTPConnection("127.0.0.1", pc.port, timeout=5)  # a kept-alive connection
    kept.request("GET", "/api/tasks", headers={"X-MonitorApp": "1", "Cookie": f"monitorapp_device={phone.token}"})
    assert kept.getresponse().read() == b"[]"
    with sock:
        assert next_event()[0] == "hello"
        status, data = local_json(pc.local, "PUT", "/api/settings", {"remote_access": False})
        assert status == 200 and data["remote_access"] is False
        assert closed_soon(next_event, timeout=1)
    with pytest.raises((OSError, http.client.HTTPException)):
        kept.request("GET", "/api/tasks", headers={"X-MonitorApp": "1"})
        kept.getresponse().read()
    kept.close()
    assert refused(pc.port)
    # Nothing left behind: no listening socket, no open connection, no thread.
    wait_for(lambda: server._conns == set() and pc.app.remote._streams == {})
    assert server.socket.fileno() == -1
    assert not [t for t in threading.enumerate() if t.name == "http-remote"]
    status, data = local_json(pc.local, "GET", "/api/remote")
    assert (data["enabled"], data["listening"], data["error"], len(data["devices"])) == (False, False, "", 1)
    assert "Phone access is off: phones are disconnected (they stay paired)" in task_logs(pc.eng)
    # Back on: no need to pair again.
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_access": True})[0] == 200
    assert phone.json("GET", "/api/tasks") == (200, [])


def test_changing_the_port_moves_the_listener(pc):
    phone = paired(pc)
    new_port = closed_port()
    q = pc.eng.bus.subscribe()
    status, data = local_json(pc.local, "PUT", "/api/settings", {"remote_port": new_port})
    assert status == 200 and data["remote_port"] == new_port
    assert refused(pc.port)
    phone.port, phone.host = new_port, f"127.0.0.1:{new_port}"
    assert phone.json("GET", "/api/tasks") == (200, [])
    remote_events = [d for e, d in [q.get(timeout=1) for _ in range(q.qsize())] if e == "remote"]
    assert remote_events[-1]["port"] == new_port and remote_events[-1]["listening"] is True
    assert remote_events[-1]["addresses"][0]["url"] == f"http://192.168.1.20:{new_port}/"


def test_a_port_that_cannot_be_used_is_reported_and_the_dashboard_keeps_working(pc):
    blocker = socket.socket()
    blocker.bind(("0.0.0.0", 0))
    blocker.listen()
    busy = blocker.getsockname()[1]
    try:
        status, data = local_json(pc.local, "PUT", "/api/settings", {"remote_port": busy})
        assert status == 200 and data["remote_port"] == busy  # saved: the status says what went wrong
        status, data = local_json(pc.local, "GET", "/api/remote")
        assert (data["enabled"], data["listening"]) == (True, False)
        assert data["error"] == f"Port {busy} is already used by another program. Choose another port."
        assert f"Phone access could not start: {data['error']}" in task_logs(pc.eng, level="warning")
        assert refused(pc.port) and local_json(pc.local, "GET", "/api/tasks") == (200, [])
    finally:
        blocker.close()
    # Turning it off and on again tries again.
    local_json(pc.local, "PUT", "/api/settings", {"remote_access": False})
    assert local_json(pc.local, "GET", "/api/remote")[1]["error"] == ""
    local_json(pc.local, "PUT", "/api/settings", {"remote_access": True})
    data = local_json(pc.local, "GET", "/api/remote")[1]
    assert (data["listening"], data["error"]) == (True, "")
    assert Phone(busy).json("GET", "/api/tasks") == (401, NOT_PAIRED)


@pytest.mark.parametrize("port, message", [
    (80, "must be a number from 1024 to 65535"), (70000, "must be a number from 1024 to 65535"),
    ("abc", "must be a number from 1024 to 65535"), (True, "must be a number from 1024 to 65535"),
    (None, "must be a number from 1024 to 65535"), ("local", "is the dashboard's own port")])
def test_the_phone_port_is_validated(pc, port, message):
    port = pc.local if port == "local" else port
    status, data = local_json(pc.local, "PUT", "/api/settings", {"remote_port": port, "theme": "dark"})
    assert status == 400 and message in data["error"]
    assert pc.eng.get_settings()["remote_port"] == pc.port and pc.eng.get_settings()["theme"] == "system"


def test_phone_access_on_the_dashboards_own_port_is_an_error_not_a_crash(eng, addresses):
    app = App(eng)
    srv = start_local(app)
    try:
        eng.update_settings({"remote_access": True, "remote_port": srv.server_address[1]})  # e.g. hand-edited
        app.remote.apply()
        data = app.remote.status()
        assert data["listening"] is False and "is the dashboard's own port" in data["error"]
        assert call(srv.server_address[1], "GET", "/api/tasks")[0] == 200
    finally:
        app.remote.close()
        stop_server(srv)


def test_concurrent_switching_leaves_one_listener_or_none(pc):
    ports = [closed_port() for _ in range(3)]

    def flip(i: int) -> None:
        for n in range(4):
            local_json(pc.local, "PUT", "/api/settings", {"remote_access": bool(n % 2 == 0),
                                                          "remote_port": ports[(i + n) % 3]})

    threads = [threading.Thread(target=flip, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    local_json(pc.local, "PUT", "/api/settings", {"remote_access": True, "remote_port": ports[0]})
    status = local_json(pc.local, "GET", "/api/remote")[1]
    assert (status["listening"], status["port"]) == (True, ports[0])
    assert len([t for t in threading.enumerate() if t.name == "http-remote"]) == 1
    assert not refused(ports[0]) and refused(ports[1]) and refused(ports[2])


def test_quitting_stops_phone_access_for_good(pc):
    pc.app.remote.close()
    assert refused(pc.port)
    pc.app.remote.apply()  # e.g. a settings change that arrives while quitting
    assert refused(pc.port) and pc.app.remote.status()["listening"] is False


# =====================================================================================
# devices
# =====================================================================================
def test_devices_survive_a_restart_and_last_seen_is_saved_at_most_once_a_minute(data_dir, monkeypatch):
    clock = [1_000_000]
    monkeypatch.setattr(remote_mod, "now_ms", lambda: clock[0])
    devices = Devices(Storage(data_dir))
    device, token = devices.add("Pixel 7", "192.168.1.30")
    clock[0] += 30_000
    assert devices.authenticate(token, "100.101.102.200")["last_ip"] == "192.168.1.30"
    clock[0] += 30_000
    seen = devices.authenticate(token, "100.101.102.200")
    assert (seen["last_seen"], seen["last_ip"]) == (clock[0], "100.101.102.200")
    reloaded = Devices(Storage(data_dir))
    assert reloaded.authenticate(token, "x")["id"] == device["id"]
    assert reloaded.authenticate(token + "x", "x") is None and reloaded.authenticate("", "x") is None
    assert [d["last_ip"] for d in reloaded.public()] == ["100.101.102.200"]


def test_a_hand_edited_devices_or_settings_file_is_tolerated(data_dir):
    data_dir.mkdir(parents=True)
    (data_dir / "devices.json").write_text(json.dumps([{"id": "d_1"}, "junk", {"id": "d_2", "token_hash": "ab"}]))
    (data_dir / "settings.json").write_text(json.dumps({"remote_access": "yes", "remote_port": "abc"}))
    assert [d["id"] for d in Devices(Storage(data_dir)).public()] == ["d_2"]
    settings = Storage(data_dir).load_settings()
    assert (settings["remote_access"], settings["remote_port"]) == (False, 8676)


def test_normalize_code():
    assert normalize_code(" ab-cd 23\t45 ") == "ABCD2345"
    assert normalize_code("o1il") == "0111"
    assert normalize_code(None) == "" and normalize_code(12345678) == ""


# =====================================================================================
# from the network, and through the real app
# =====================================================================================
def _lan_ip() -> str | None:
    ip = remote_mod._route_ip("8.8.8.8")
    return ip if ip and not ip.startswith("127.") else None


@pytest.mark.skipif(_lan_ip() is None, reason="this machine has no network address")
def test_a_phone_on_the_network(pc):
    ip = _lan_ip()
    phone = Phone(pc.port, addr=ip)
    assert phone.json("GET", "/api/bootstrap") == (401, NOT_PAIRED)
    phone = paired(pc, addr=ip)
    status, boot = phone.json("GET", "/api/bootstrap")
    assert status == 200 and boot["client"]["remote"] is True
    assert boot["remote"]["devices"][0]["last_ip"] == ip
    assert f"Paired a new phone: 'Pixel 7' ({ip})" in task_logs(pc.eng)
    # The dashboard itself is not on the network.
    with pytest.raises(OSError):
        socket.create_connection((ip, pc.local), timeout=1).close()


def test_the_app_starts_phone_access_when_it_is_on_and_stops_it_at_quit(tmp_path, dummy, monkeypatch):
    monkeypatch.setattr(app_mod, "open_app_window", lambda url, data_dir, theme=None: None)
    data, port, remote_port = tmp_path / "data", closed_port(), closed_port()
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"remote_access": True, "remote_port": remote_port}))
    result: dict[str, int] = {}
    thread = threading.Thread(target=lambda: result.setdefault("rc", app_mod.main(
        ["--no-window", "--port", str(port), "--data-dir", str(data)])))
    thread.start()
    try:
        wait_for(lambda: not refused(remote_port), timeout=10)
        assert Phone(remote_port).json("GET", "/api/bootstrap") == (401, NOT_PAIRED)
        assert local_json(port, "GET", "/api/remote")[1]["listening"] is True
    finally:
        call(port, "POST", "/api/shutdown", None, MUTATE)
        thread.join(15)
    assert result["rc"] == 0 and refused(remote_port)


def test_the_remote_event_object_has_no_code_and_no_tokens(pc):
    phone = paired(pc)
    q: queue.Queue = pc.eng.bus.subscribe()
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    event, data = q.get(timeout=1)
    while event != "remote":
        event, data = q.get(timeout=1)
    text = json.dumps(data)
    assert code not in text and phone.token not in text and "token_hash" not in text
    assert set(data) == {"enabled", "listening", "port", "error", "tailscale_only", "addresses", "devices", "pairing"}
    assert set(data["devices"][0]) == {"id", "name", "created_at", "last_seen", "last_ip", "current"}


# =====================================================================================
# Tailscale only
# =====================================================================================
def test_is_tailscale():
    assert remote_mod.is_tailscale("100.101.102.103") and remote_mod.is_tailscale("100.64.0.1")
    assert remote_mod.is_tailscale("fd7a:115c:a1e0::1234")  # a phone's tailnet IPv6
    for ip in ("100.128.0.1", "100.63.255.255", "192.168.1.20", "127.0.0.1", "8.8.8.8", "::1", "fd7a:115c:a1e1::1",
               "", "nope"):
        assert not remote_mod.is_tailscale(ip), ip


def test_tailscale_only_refuses_other_addresses_and_drops_open_connections(pc):
    phone = paired(pc)
    sock, status_line, _ = open_stream(phone)
    assert b"200" in status_line
    status, settings = local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": True})
    assert status == 200 and settings["remote_tailscale_only"] is True
    # The open event stream (from 127.0.0.1, not a Tailscale address) is cut off...
    sock.settimeout(5)
    try:
        while sock.recv(4096):
            pass
    except OSError:
        pass
    sock.close()
    # ...and new ones are refused, even with a valid cookie: a LAN address is closed before a
    # byte is read; 127.0.0.1 (maybe `tailscale serve`) gets a 403 once its headers show it
    # isn't passing on a request from the tailnet.
    assert phone.call("GET", "/api/bootstrap")[0] == 403
    assert not pc.app.remote.peer_allowed("192.168.1.30") and pc.app.remote.peer_allowed("127.0.0.1")
    status, remote = local_json(pc.local, "GET", "/api/remote")
    assert remote["tailscale_only"] is True and remote["listening"] is True
    assert remote["addresses"] == [{"kind": "tailscale", "address": "100.101.102.103",
                                    "url": f"http://100.101.102.103:{pc.port}/"}]
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]
    assert code["urls"] == [f"http://100.101.102.103:{pc.port}/pair?code={code['code']}"]
    # A Tailscale peer still gets in (the address check is the only change).
    assert pc.app.remote.peer_allowed("100.101.102.103") and not pc.app.remote.peer_allowed("192.168.1.30")
    # Off again: the same phone works without pairing again.
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": False})[0] == 200
    assert phone.json("GET", "/api/bootstrap")[0] == 200


def test_tailscale_only_in_a_hand_edited_settings_file_must_be_true_to_count(data_dir):
    data_dir.mkdir(parents=True)
    (data_dir / "settings.json").write_text(json.dumps({"remote_tailscale_only": "yes"}), "utf-8")
    assert Storage(data_dir).load_settings()["remote_tailscale_only"] is False
    (data_dir / "settings.json").write_text(json.dumps({"remote_tailscale_only": True}), "utf-8")
    assert Storage(data_dir).load_settings()["remote_tailscale_only"] is True


# =====================================================================================
# https through `tailscale serve` (iPhones reload plain http pages on every tap)
# =====================================================================================
SERVE_HOST = "server.tail0ad822.ts.net"


def through_serve(pc, ip: str = "100.101.102.103", proto: str = "https") -> Phone:
    """A phone whose requests `tailscale serve` passes on to 127.0.0.1:<phone port>."""
    return Phone(pc.port, host=SERVE_HOST, forwarded={"X-Forwarded-For": ip, "X-Forwarded-Proto": proto,
                                                      "X-Forwarded-Host": SERVE_HOST})


def test_serve_urls_from_status():
    status = {"TCP": {"443": {"HTTPS": True}}, "Web": {
        f"{SERVE_HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8676"}}},
        f"{SERVE_HOST}:8443": {"Handlers": {"/": {"Proxy": "http://localhost:8676"}}},
        f"{SERVE_HOST}:9443": {"Handlers": {"/": {"Proxy": "127.0.0.1:8676"}}},
        f"{SERVE_HOST}:10000": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8686"}}},  # the dashboard: never
        f"{SERVE_HOST}:10001": {"Handlers": {"/": {"Proxy": "https+insecure://127.0.0.1:8676"}}},
        f"{SERVE_HOST}:10002": {"Handlers": {"/app": {"Proxy": "http://127.0.0.1:8676"}}},
        f"{SERVE_HOST}:10003": {"Handlers": {"/": {"Path": "/srv/www"}}},
    }}
    assert remote_mod.serve_urls_from_status(status, 8676) == [
        f"https://{SERVE_HOST}/", f"https://{SERVE_HOST}:8443/", f"https://{SERVE_HOST}:9443/"]
    for junk in (None, [], {}, {"Web": []}, {"Web": {"x": None}}, {"Web": {"x:443": {"Handlers": []}}}):
        assert remote_mod.serve_urls_from_status(junk, 8676) == []


def test_tailscale_serve_urls_without_tailscale(monkeypatch):
    monkeypatch.setattr(remote_mod, "_tailscale_exe", lambda: None)
    monkeypatch.setitem(remote_mod._serve_cache, "at", -1e9)
    assert remote_mod.tailscale_serve_urls(8676) == []


def test_the_https_address_comes_first_and_pairing_links_use_it(pc, monkeypatch):
    monkeypatch.setattr(remote_mod, "tailscale_serve_urls", lambda port: [f"https://{SERVE_HOST}/"])
    remote = local_json(pc.local, "GET", "/api/remote")[1]
    assert [a["kind"] for a in remote["addresses"]] == ["tailscale_https", "lan", "tailscale"]
    assert remote["addresses"][0] == {"kind": "tailscale_https", "address": SERVE_HOST, "url": f"https://{SERVE_HOST}/"}
    started = local_json(pc.local, "POST", "/api/remote/pairing")[1]
    assert started["urls"] == [f"https://{SERVE_HOST}/pair?code={started['code']}",
                               f"http://192.168.1.20:{pc.port}/pair?code={started['code']}",
                               f"http://100.101.102.103:{pc.port}/pair?code={started['code']}"]


def test_a_phone_through_tailscale_serve_pairs_and_saves_with_tailscale_only(pc):
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": True})[0] == 200
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    phone = through_serve(pc)
    status, headers, body = phone.pair(code, "iPhone")
    assert status == 200, body
    assert "; Secure" in headers["set-cookie"]  # it came in over https
    assert phone.json("GET", "/api/bootstrap")[0] == 200
    assert phone.json("PUT", "/api/settings", {"sound": False})[0] == 200  # writes: Origin https://<host>
    # The forwarded address is the one remembered (and used for pairing lockouts).
    device = local_json(pc.local, "GET", "/api/remote")[1]["devices"][0]
    assert device["last_ip"] == "100.101.102.103"
    # The page's own origin over https only: http://<host> is another site.
    status, _, _ = phone.call("PUT", "/api/settings", {"sound": True}, extra={"Origin": f"http://{SERVE_HOST}"})
    assert status == 403
    sock, status_line, _ = open_stream(phone, "".join(f"{k}: {v}\r\n" for k, v in phone.forwarded.items()))
    assert b"200" in status_line
    sock.close()


def test_tailscale_only_refuses_what_tailscale_serve_passes_on_from_outside_the_tailnet(pc):
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": True})[0] == 200
    funnel = through_serve(pc, ip="203.0.113.9")  # Tailscale Funnel: someone on the internet
    assert funnel.call("GET", "/pair")[0] == 403
    assert funnel.call("GET", "/api/settings")[0] == 403
    assert through_serve(pc, ip="fd7a:115c:a1e0::77").call("GET", "/api/settings")[0] == 401  # tailnet IPv6: not paired yet
    # Without "Tailscale only", anyone who can reach the port may try to pair, as before.
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": False})[0] == 200
    assert funnel.call("GET", "/api/settings")[0] == 401


def test_tailscale_only_refuses_tailscale_funnel_even_with_a_tailnet_address(pc):
    """`tailscale serve` marks what Funnel passes on from the internet with Tailscale-Funnel-Request."""
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": True})[0] == 200
    funnel = through_serve(pc)  # X-Forwarded-For 100.101.102.103
    funnel.forwarded["Tailscale-Funnel-Request"] = "?1"
    for path in ("/pair", "/api/ping", "/api/settings"):
        status, _, body = funnel.call("GET", path)
        assert (status, body) == (403, b"Phone access is Tailscale only")
    status, _, _ = funnel.call("POST", "/api/pair", {"code": "ABCD-EFGH"})
    assert status == 403
    assert through_serve(pc).call("GET", "/api/settings")[0] == 401  # without the header: served as before
    # The header counts only from this computer, like X-Forwarded-For.
    from monitorapp import server as server_mod
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(server_mod, "is_loopback", lambda ip: False)
        mp.setattr(remote_mod, "is_tailscale", lambda ip: ip == "127.0.0.1")  # as if 127.0.0.1 were a tailnet peer
        assert Phone(pc.port, forwarded={"Tailscale-Funnel-Request": "?1"}).call("GET", "/api/settings")[0] == 401
    # Without "Tailscale only", Funnel is let through to pairing, as before.
    assert local_json(pc.local, "PUT", "/api/settings", {"remote_tailscale_only": False})[0] == 200
    assert funnel.call("GET", "/api/settings")[0] == 401


def test_forwarded_headers_count_only_from_this_computer(pc, monkeypatch):
    """X-Forwarded-For from a phone on the network is ignored: it can't pick its own address."""
    monkeypatch.setattr(remote_mod, "is_loopback", lambda ip: False)
    from monitorapp import server as server_mod
    monkeypatch.setattr(server_mod, "is_loopback", lambda ip: False)
    code = local_json(pc.local, "POST", "/api/remote/pairing")[1]["code"]
    phone = Phone(pc.port, forwarded={"X-Forwarded-For": "100.101.102.103", "X-Forwarded-Proto": "https"})
    phone.scheme = "http"  # the page really is plain http
    status, headers, body = phone.pair(code)
    assert status == 200, body
    assert "Secure" not in headers["set-cookie"]
    device = local_json(pc.local, "GET", "/api/remote")[1]["devices"][0]
    assert device["last_ip"] == "127.0.0.1"
