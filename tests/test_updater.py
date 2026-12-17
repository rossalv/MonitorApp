"""In-app updates: monitorapp/updater.py, its API, app.py's restart, main.py's crash
guard and the launchers' restart loops.

GitHub is faked on 127.0.0.1 (the updater's constants are monkeypatched to it, over
http). Every install goes into an app folder under tmp_path, never into this repo."""

from __future__ import annotations

import email.utils
import importlib.util
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from monitorapp import __version__
from monitorapp import app as app_mod
from monitorapp import updater as upd
from monitorapp.engine import ApiError
from monitorapp.remote import PC_ONLY
from monitorapp.server import App
from tests.test_core import MUTATE, call, closed_port, data_dir, dummy, eng, make_engine, wait_for  # noqa: F401
from tests.test_remote import (addresses, local_json, open_stream, paired, pc, refused,  # noqa: F401
                               start_local, stop_server)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO = "rossalv/MonitorApp"
TOP = "rossalv-MonitorApp-1a2b3c4"  # GitHub's top folder in a zipball: owner-repo-sha
REAL = (upd.REPO, upd.API_BASE, set(upd.ALLOWED_HOSTS), upd.SCHEME)
STATUS_KEYS = {"current", "auto_check", "checking", "last_checked", "check_error", "latest", "available",
               "skipped", "install", "can_install", "cannot_install_reason", "last_result"}


def init_py(version: str) -> bytes:
    return f'"""MonitorApp."""\n\nAPP_NAME = "MonitorApp"\n__version__ = "{version}"\n'.encode()


# The app folder before (1.1.0) and the files of the release (1.2.0).
OLD = {
    "main.py": b"print('main')\n",
    "run.bat": b"@echo off\r\nrem launcher\r\n",
    "run.sh": b"#!/usr/bin/env sh\necho run\n",
    "requirements.txt": b"curl_cffi>=0.10\n",
    "README.md": b"# MonitorApp\n",
    "monitorapp/__init__.py": init_py("1.1.0"),
    "monitorapp/app.py": b"def main(argv=None):\n    return 0\n",
    "monitorapp/monitors/shopify.py": b"# shopify\n",
    "monitorapp/monitors/old_store.py": b"# a store type removed in 1.2.0\n",
    "monitorapp/web/index.html": b"<!doctype html>\n",
    "tests/test_old.py": b"def test_old():\n    pass\n",
    "docs/ARCHITECTURE.md": b"# Architecture\n",
}
NEW = {k: v for k, v in OLD.items() if k not in ("monitorapp/monitors/old_store.py", "tests/test_old.py")}
NEW.update({
    "monitorapp/__init__.py": init_py("1.2.0"),
    "monitorapp/app.py": b"def main(argv=None):\n    return 0  # 1.2.0\n",
    "monitorapp/monitors/new_store.py": b"# new in 1.2.0\n",
    "monitorapp/extras/helper.py": b"# a new folder in 1.2.0\n",
    "docs/UPDATES.md": b"# Updates\n",
})
USER_FILES = {  # in the app folder but not MonitorApp's own: never changed
    "data/settings.json": b'{"discord_webhook": "https://discord.com/api/webhooks/1/abc", "theme": "dark"}',
    "data/tasks.json": b'[{"id": "t_1"}]',
    "data/state/t_1.json": b'{"seen": [1, 2]}',
    ".venv/pyvenv.cfg": b"home = /usr/bin\n",
    "venv/marker": b"x",
    "my notes.txt": b"mine\n",
    "monitorapp/monitors/__pycache__/old_store.cpython-311.pyc": b"\x00\x01",
}


def write_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def tree(root: Path, skip: tuple[str, ...] = ()) -> dict[str, bytes]:
    out = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if path.is_file() and not rel.startswith(skip):
            out[rel] = path.read_bytes()
    return out


def make_zip(files: dict[str, bytes], top: str = TOP, extra: list | None = None) -> bytes:
    """A zip shaped like GitHub's zipball: everything in one top folder, folder entries
    included, run.sh executable. ``extra``: (name or ZipInfo, data) added as they are."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{top}/", b"")
        for rel, data in files.items():
            info = zipfile.ZipInfo(f"{top}/{rel}", (2026, 12, 1, 10, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100755 if rel.endswith(".sh") else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
        for name, data in extra or []:
            zf.writestr(name, data)
    return buf.getvalue()


def release_json(tag: str = "v1.2.0", **kw) -> dict:
    version = tag.lstrip("v")
    return {"tag_name": tag, "name": f"MonitorApp {version}", "draft": False, "prerelease": False,
            "body": "## What's new\n\n- Faster checks\n- **Update button**",
            "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
            "published_at": "2026-12-01T10:00:00Z", **kw}


class FakeGitHub:
    """api.github.com and codeload.github.com on one local server. ``release`` is what
    /releases/latest returns (None: 404), ``zips[tag]`` the zipball, which is served
    after a redirect (like GitHub's) unless ``redirect`` is None."""

    def __init__(self) -> None:
        self.release: dict | None = release_json()
        self.etag = '"release-1"'
        self.latest_reply: tuple[int, dict, bytes] | None = None  # overrides the release
        self.zips: dict[str, bytes] = {}
        self.redirect: str | None = "{base}/codeload/{tag}"
        self.content_length = True
        self.cut_off = False
        self.drip: float = 0.0  # > 0: send the zip 200 bytes at a time, this many seconds apart
        self.drip_size = 200
        self.hits: list[tuple[str, dict]] = []
        self.assets: dict[int, bytes] = {}  # release files by asset id (served after a redirect)
        gh = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                gh.hits.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                status, headers, body = gh.route(self)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                if gh.drip and len(body) > gh.drip_size:
                    for i in range(0, len(body), gh.drip_size):
                        try:
                            self.wfile.write(body[i:i + gh.drip_size])
                            self.wfile.flush()
                        except OSError:
                            return
                        time.sleep(gh.drip)
                    return
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def paths(self) -> list[str]:
        return [p for p, _ in self.hits]

    def route(self, h: BaseHTTPRequestHandler) -> tuple[int, dict, bytes]:
        if h.path == f"/repos/{REPO}/releases/latest":
            if self.latest_reply:
                return self.latest_reply
            if self.release is None:
                return 404, {"Content-Type": "application/json"}, b'{"message": "Not Found"}'
            if h.headers.get("If-None-Match") == self.etag:
                return 304, {"ETag": self.etag}, b""
            body = json.dumps(self.release).encode()
            return 200, {"Content-Type": "application/json", "ETag": self.etag,
                         "Content-Length": str(len(body))}, body
        m = re.fullmatch(f"/repos/{REPO}/zipball/(.+)", h.path)
        if m and self.redirect:
            return 302, {"Location": self.redirect.format(base=self.base, port=self.port, tag=m[1]),
                         "Content-Length": "0"}, b""
        m = re.fullmatch(f"/repos/{REPO}/releases/assets/([0-9]+)", h.path)
        if m and int(m[1]) in self.assets and h.headers.get("Accept") == "application/octet-stream":
            return 302, {"Location": f"{self.base}/storage/{m[1]}?sig=x", "Content-Length": "0"}, b""
        m = re.fullmatch("/storage/([0-9]+)[?]sig=x", h.path)
        if m and int(m[1]) in self.assets:
            data = self.assets[int(m[1])]
            return 200, {"Content-Type": "application/octet-stream", "Content-Length": str(len(data))}, data
        m = re.fullmatch(f"/repos/{REPO}/zipball/(.+)", h.path)
        m = m or re.fullmatch("/codeload/(.+)", h.path)
        if m and m[1] in self.zips:
            data = self.zips[m[1]]
            headers = {"Content-Type": "application/zip"}
            if self.content_length:
                headers["Content-Length"] = str(len(data) + (5000 if self.cut_off else 0))
            return 200, headers, data
        return 404, {"Content-Length": "9"}, b"not found"


@pytest.fixture(autouse=True)
def no_real_github(monkeypatch):
    """No test here asks the real GitHub (the app's own first check included)."""
    monkeypatch.setattr(upd, "API_BASE", f"http://127.0.0.1:{closed_port()}")
    monkeypatch.setattr(upd, "SCHEME", "http")
    monkeypatch.setattr(upd, "ALLOWED_HOSTS", {"127.0.0.1"})
    # The tests model an installed 1.1.0 and a 1.2.0 release, whatever version this
    # checkout really is (otherwise releasing 1.2.0 itself would mean "no update" here).
    monkeypatch.setattr(upd, "__version__", "1.1.0")


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(upd, "API_BASE", fake.base)
    monkeypatch.setattr(upd, "SCHEME", "http")
    monkeypatch.setattr(upd, "ALLOWED_HOSTS", {"127.0.0.1"})
    monkeypatch.setattr(upd, "MANUAL_CHECK_GAP_S", 0.0)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def app_dir(tmp_path) -> Path:
    """An installed MonitorApp 1.1.0 (from a release zip, so no .git), its data folder
    inside it as by default."""
    root = tmp_path / "MonitorApp"
    write_tree(root, OLD)
    write_tree(root, USER_FILES)
    os.chmod(root / "run.sh", 0o755)
    return root


def make_updater(app_dir: Path, current: str = "1.1.0", **kw) -> upd.Updater:
    return upd.Updater(app_dir / "data", app_root=app_dir, current=current, **kw)


def install_and_wait(u: upd.Updater, version: str = "1.2.0") -> dict:
    """Check, install, and wait until it restarts (or fails before changing anything)."""
    restarted = threading.Event()
    u.on_restart = restarted.set
    assert u.check()["available"]
    u.install(version)
    wait_for(lambda: restarted.is_set() or u.status()["install"]["state"] == "failed", timeout=15)
    return u.status()


# =====================================================================================
# versions and checking
# =====================================================================================
@pytest.mark.parametrize("text, expected", [
    ("v1.2.0", (1, 2, 0)), ("1.2.0", (1, 2, 0)), ("v10.0.12", (10, 0, 12)),
    ("1.2", None), ("v1.2.0-beta", None), ("1.2.0rc1", None), ("V1.2.0", None), (" 1.2.0", None),
    ("latest", None), ("", None), (None, None), (120, None),
    ("v\uff11.\uff12.\uff10", None), ("\u0661.2.0", None),  # fullwidth / Arabic-Indic digits are digits to \d
])
def test_parse_version(text, expected):
    assert upd.parse_version(text) == expected


def test_a_check_finds_a_newer_release_and_caches_it(gh, app_dir):
    u = make_updater(app_dir)
    status = u.check()
    assert set(status) == STATUS_KEYS
    assert status["available"] is True and status["check_error"] is None and status["checking"] is False
    assert status["latest"] == {"version": "1.2.0", "name": "MonitorApp 1.2.0",
                                "notes": "## What's new\n\n- Faster checks\n- **Update button**",
                                "url": f"https://github.com/{REPO}/releases/tag/v1.2.0",
                                "published_at": "2026-12-01T10:00:00Z"}
    assert status["current"] == "1.1.0" and status["install"] == {"state": "idle", "progress": None, "error": None}
    assert status["can_install"] is True and status["cannot_install_reason"] is None
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", status["last_checked"])
    path, headers = gh.hits[-1]
    assert path == f"/repos/{REPO}/releases/latest" and headers["user-agent"] == "MonitorApp/1.1.0"
    cache = json.loads((app_dir / "data" / "update.json").read_text())
    assert cache["etag"] == gh.etag and cache["latest"]["tag"] == "v1.2.0"
    # A new Updater (the next start) knows it without asking.
    assert make_updater(app_dir).status()["available"] is True and len(gh.hits) == 1


@pytest.mark.parametrize("release", [
    release_json("v1.1.0"), release_json("v1.0.9"), release_json("1.1.0"),
    release_json("v1.3.0", prerelease=True), release_json("v1.3.0", draft=True),
    release_json("v1.3.0-beta"), release_json("nightly"),
])
def test_nothing_is_available_for_older_equal_or_unusable_releases(gh, app_dir, release):
    gh.release = release
    status = make_updater(app_dir).check()
    assert status["available"] is False and status["check_error"] is None
    usable = upd.parse_version(release["tag_name"]) and not (release["draft"] or release["prerelease"])
    assert (status["latest"] is not None) == bool(usable)


def test_a_tag_without_v_works_and_an_odd_release_url_is_replaced(gh, app_dir):
    gh.release = release_json("1.2.0", html_url="https://evil.example/phish", name=None, body=None,
                              published_at=12)
    status = make_updater(app_dir).check()
    assert status["available"] is True
    assert status["latest"] == {"version": "1.2.0", "name": "MonitorApp 1.2.0", "notes": "",
                                "url": f"https://github.com/{REPO}/releases/tag/1.2.0", "published_at": None}


def test_no_release_yet_is_not_an_error(gh, app_dir):
    gh.release = None
    status = make_updater(app_dir).check()
    assert (status["available"], status["latest"], status["check_error"]) == (False, None, None)


def test_the_etag_is_sent_and_an_unchanged_answer_keeps_the_release(gh, app_dir):
    u = make_updater(app_dir)
    u.check()
    first = u.status()["last_checked"]
    time.sleep(1.1)
    status = u.check()
    assert gh.hits[-1][1].get("if-none-match") == gh.etag  # GitHub: a 304 doesn't count against the limit
    assert status["available"] is True and status["latest"]["version"] == "1.2.0"
    assert status["last_checked"] > first


def test_a_manual_check_runs_at_most_once_a_minute(gh, app_dir, monkeypatch):
    monkeypatch.setattr(upd, "MANUAL_CHECK_GAP_S", 60.0)
    u = make_updater(app_dir)
    u.check()
    u.check()
    u.check()
    assert len(gh.hits) == 1


@pytest.mark.parametrize("reply, message", [
    ((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "in 590 s"}, b'{"message": "API rate limit exceeded"}'),
     "GitHub allows 60 update checks an hour and they're used up for now. Try again in 10 minutes."),
    ((429, {"Retry-After": "60"}, b""),
     "GitHub allows 60 update checks an hour and they're used up for now. Try again in 1 minute."),
    ((403, {"X-RateLimit-Remaining": "0"}, b""),
     "GitHub allows 60 update checks an hour and they're used up for now. Try again later."),
    ((403, {}, b'{"message": "Forbidden"}'), "GitHub answered with an error (HTTP 403). Try again later."),
    ((500, {}, b"oops"), "GitHub answered with an error (HTTP 500). Try again later."),
    ((200, {"Content-Type": "text/html"}, b"<html>captive portal</html>"), upd.JUNK),
    ((200, {}, b"[1, 2]"), upd.JUNK),
    ((200, {}, b"\xff\xfe"), upd.JUNK),
    ((200, {}, b"{" + b" " * (upd.MAX_API_BYTES + 10) + b"}"), upd.JUNK),
])
def test_github_errors_become_plain_messages(gh, app_dir, reply, message):
    u = make_updater(app_dir)
    u.check()  # a good answer first: an error later keeps what is known
    status_code, headers, body = reply
    if headers.get("X-RateLimit-Reset") == "in 590 s":
        headers = {**headers, "X-RateLimit-Reset": str(int(time.time()) + 590)}
    gh.latest_reply = status_code, headers, body
    status = u.check()
    assert status["check_error"] == message
    assert status["available"] is True and status["latest"]["version"] == "1.2.0"


LIMITED = "GitHub allows 60 update checks an hour and they're used up for now. Try again {}."


@pytest.mark.parametrize("headers, when", [
    ({"Retry-After": "in 290 s as a date"}, "in 5 minutes"),
    ({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, "in 1 minute"),  # already past
    ({"Retry-After": "nan"}, "later"),
    ({"Retry-After": "inf"}, "later"),
    ({"Retry-After": "-inf"}, "later"),
    ({"Retry-After": "1e400"}, "later"),
    ({"Retry-After": "soon"}, "later"),
    ({"Retry-After": "Wed, 99 Foo 2015 99:99:99 GMT"}, "later"),
    ({"Retry-After": "1e12"}, "in 60 minutes"),  # never more than GitHub's hour
    ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "nan"}, "later"),
    ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "inf"}, "later"),
])
def test_an_odd_retry_after_still_gives_the_plain_rate_limit_message(gh, app_dir, headers, when):
    if headers.get("Retry-After") == "in 290 s as a date":
        future = datetime.now(timezone.utc) + timedelta(seconds=290)
        headers = {"Retry-After": email.utils.format_datetime(future, usegmt=True)}
    gh.latest_reply = 429, headers, b""
    assert make_updater(app_dir).check()["check_error"] == LIMITED.format(when)


def test_offline(gh, app_dir, monkeypatch):
    monkeypatch.setattr(upd, "API_BASE", f"http://127.0.0.1:{closed_port()}")
    status = make_updater(app_dir).check()
    assert status["check_error"] == upd.OFFLINE and status["last_checked"] is None and status["latest"] is None


def test_only_github_over_https_is_ever_asked(monkeypatch):
    assert REAL == ("rossalv/MonitorApp", "https://api.github.com",
                    {"api.github.com", "codeload.github.com", "github.com", "release-assets.githubusercontent.com",
                     "objects.githubusercontent.com"}, "https")
    monkeypatch.setattr(upd, "ALLOWED_HOSTS", REAL[2])
    monkeypatch.setattr(upd, "SCHEME", REAL[3])
    for url in ("https://api.github.com/repos/x", "https://codeload.github.com/a/b/legacy.zip/refs/tags/v1",
                "https://github.com/rossalv/MonitorApp", "https://release-assets.githubusercontent.com/x?sig=1"):
        upd._check_url(url)
    for url in ("http://api.github.com/repos/x", "https://evil.example/x", "https://github.com.evil.example/x",
                "https://user:pw@github.com/x", "ftp://github.com/x", "https://raw.githubusercontent.com/x",
                "file:///etc/passwd", "https:///x"):
        with pytest.raises(upd.UpdateError):
            upd._check_url(url)
    ctx = upd._tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True


def test_automatic_checks_follow_the_setting(gh, app_dir):
    settings = {"update_check": False}
    u = make_updater(app_dir, get_settings=lambda: settings, first_delay=0.05, tick=0.05)
    u.start()
    try:
        time.sleep(0.4)
        assert gh.hits == [] and u.status()["auto_check"] is False
        settings["update_check"] = True
        u.settings_changed()
        wait_for(lambda: len(gh.hits) == 1)
        time.sleep(0.3)
        assert len(gh.hits) == 1  # the next one in 24 h
        assert u.status()["auto_check"] is True and u.status()["available"] is True
    finally:
        u.close()


def test_automatic_checks_go_on_after_a_failed_install(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip({**NEW, "monitorapp/__init__.py": init_py("1.3.0")})  # fails its checks
    u = make_updater(app_dir, first_delay=0.05, tick=0.05)
    assert install_and_wait(u)["install"]["state"] == "failed"
    checks = lambda: gh.paths().count(f"/repos/{REPO}/releases/latest")  # noqa: E731
    assert checks() == 1
    u.start()
    try:
        wait_for(lambda: checks() == 2, timeout=5)
        assert u.status()["install"]["state"] == "failed"
    finally:
        u.close()


def test_skip_unskip_and_the_events(gh, app_dir):
    events: list[tuple[str, dict]] = []
    u = make_updater(app_dir, publish=lambda e, d: events.append((e, d)))
    u.check()
    assert u.skip("v1.2.0")["skipped"] == "1.2.0" and events[-1][1]["skipped"] == "1.2.0"
    assert make_updater(app_dir).status()["skipped"] == "1.2.0"  # remembered
    assert u.unskip()["skipped"] is None
    with pytest.raises(ApiError):
        u.skip("soon")
    assert {e for e, _ in events} == {"update"} and all(set(d) == STATUS_KEYS for _, d in events)
    assert any(d["checking"] for _, d in events)  # "checking" is shown while GitHub is asked


# =====================================================================================
# downloading
# =====================================================================================
def test_download_follows_the_redirect_and_reports_progress(gh, tmp_path):
    gh.zips["v1.2.0"] = data = make_zip(NEW)
    progress: list = []
    path = upd.download("v1.2.0", tmp_path / "updates", progress.append)
    assert path == tmp_path / "updates" / "v1.2.0.zip" and path.read_bytes() == data
    assert gh.paths() == [f"/repos/{REPO}/zipball/v1.2.0", "/codeload/v1.2.0"]
    assert progress[0] == 0.0 and progress[-1] == 1.0 and progress == sorted(progress)
    assert list((tmp_path / "updates").iterdir()) == [path]


def test_download_without_a_size_reports_no_percentage(gh, tmp_path):
    gh.zips["v1.2.0"] = make_zip(NEW)
    gh.content_length = False
    progress: list = []
    upd.download("v1.2.0", tmp_path, progress.append)
    assert progress == [None]


@pytest.mark.parametrize("target", [
    "http://localhost:{port}/codeload/{tag}",  # another host
    "https://127.0.0.1:{port}/codeload/{tag}",  # another scheme than the one allowed
    "http://user:pw@127.0.0.1:{port}/codeload/{tag}",
])
def test_a_redirect_off_the_allowed_hosts_is_not_followed(gh, tmp_path, target):
    gh.zips["v1.2.0"] = make_zip(NEW)
    gh.redirect = target
    with pytest.raises(upd.UpdateError, match="another address"):
        upd.download("v1.2.0", tmp_path)
    assert gh.paths() == [f"/repos/{REPO}/zipball/v1.2.0"]  # the next hop was never requested
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("content_length", [True, False])
def test_a_download_over_the_cap_is_stopped(gh, tmp_path, monkeypatch, content_length):
    gh.zips["v1.2.0"] = make_zip({**NEW, "docs/big.bin": os.urandom(300_000)})
    gh.content_length = content_length
    monkeypatch.setattr(upd, "MAX_DOWNLOAD", 100_000)
    with pytest.raises(upd.UpdateError, match="bigger than"):
        upd.download("v1.2.0", tmp_path)
    assert list(tmp_path.iterdir()) == []  # no .part left behind


def test_a_cut_off_or_missing_download(gh, tmp_path):
    gh.zips["v1.2.0"] = make_zip(NEW)
    gh.cut_off = True
    with pytest.raises(upd.UpdateError, match="cut off"):
        upd.download("v1.2.0", tmp_path)
    with pytest.raises(upd.UpdateError, match="doesn't have the files"):
        upd.download("v9.9.9", tmp_path)
    with pytest.raises(upd.UpdateError):
        upd.download("../../etc", tmp_path)
    assert list(tmp_path.iterdir()) == []


# =====================================================================================
# checking the zip
# =====================================================================================
def zip_file(tmp_path: Path, data: bytes) -> Path:
    path = tmp_path / "release.zip"
    path.write_bytes(data)
    return path


def test_a_good_release_zip(tmp_path):
    extra = [(f"{TOP}/data/settings.json", b"{}"), (f"{TOP}/.venv/x", b""), (f"{TOP}/venv/y", b""),
             (f"{TOP}/.git/config", b""), (f"{TOP}/DATA/tasks.json", b"[]")]
    bundle = upd.check_zip(zip_file(tmp_path, make_zip(NEW, extra=extra)), "1.2.0")
    assert sorted(bundle.files) == sorted(NEW)  # without the top folder; data/.venv/venv/.git ignored
    assert bundle.version == "1.2.0"


def symlink(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = 0o120777 << 16
    return info


@pytest.mark.parametrize("name, why", [
    ("/etc/cron.d/evil", "absolute"),
    ("C:/Windows/evil.py", "absolute"),
    (f"{TOP}/../evil.py", "outside its folder"),
    (f"{TOP}/monitorapp/../../evil.py", "outside its folder"),
    (f"{TOP}/./main2.py", "outside its folder"),
    (f"{TOP}//x.py", "outside its folder"),
    (f"{TOP}\\evil.py", "backslash"),
    (f"{TOP}/monitorapp\\evil.py", "backslash"),
    (f"{TOP}/docs/CON", "reserved"),
    (f"{TOP}/docs/nul.txt", "reserved"),
    (f"{TOP}/monitorapp/com1.py", "reserved"),
    (f"{TOP}/LPT9", "reserved"),
    (f"{TOP}/aux/x.py", "reserved"),
    (f"{TOP}/monitorapp/nul .txt", "reserved"),  # Windows opens the device for these too
    (f"{TOP}/monitorapp/CON .py", "reserved"),
    (f"{TOP}/docs/com1 .log", "reserved"),
    (f"{TOP}/docs/Lpt\u00b3.md", "reserved"),
    (f"{TOP}/conout$.txt", "reserved"),
    (f"{TOP}/VENV~1/Lib/site-packages/sitecustomize.py", "short name"),  # 8.3 alias of .venv
    (f"{TOP}/GIT~1/hooks/post-merge", "short name"),
    (f"{TOP}/monitorapp/APP~1.PY", "short name"),
    (f"{TOP}/docs/notes.", "dot or space"),
    (f"{TOP}/docs/notes ", "dot or space"),
    (f"{TOP}/docs /x.md", "dot or space"),
    (f"{TOP}/main.py:Zone.Identifier", "Windows doesn't allow"),
    (f"{TOP}/docs/a|b.md", "Windows doesn't allow"),
    (f"{TOP}/docs/a\x01.md", "Windows doesn't allow"),
    (symlink(f"{TOP}/monitorapp/link.py"), "link"),
    (f"{TOP}/readme.MD", "two files named"),
    (f"{TOP}/MONITORAPP/app.py", "two files named"),
    ("other-top/x.py", "more than one top folder"),
    ("loose.py", "more than one top folder"),
    (f"{TOP}/docs/ARCHITECTURE.md/x", "both a file and a folder"),
])
def test_a_zip_with_a_dangerous_name_is_refused(tmp_path, name, why):
    path = zip_file(tmp_path, make_zip(NEW, extra=[(name, b"x")]))
    with pytest.raises(upd.UpdateError, match=re.escape(why)) as exc:
        upd.check_zip(path, "1.2.0")
    assert str(exc.value).startswith("The download doesn't look like a MonitorApp release")


def test_names_that_only_look_reserved_are_fine(tmp_path):
    names = ["monitorapp/console.py", "monitorapp/nullable.py", "docs/auxiliary.md", "docs/com10.md",
             "docs/con-test.md", "docs/a~b.md", "tests/test_~x.py"]
    bundle = upd.check_zip(zip_file(tmp_path, make_zip({**NEW, **{n: b"# ok\n" for n in names}})), "1.2.0")
    assert set(names) <= set(bundle.files)


@pytest.mark.parametrize("rel, source, where", [
    ("main.py", OLD["main.py"] + b"print((\n", "main.py, line 2"),
    ("monitorapp/app.py", b"def main(argv=None):\nreturn 0\n", "monitorapp/app.py, line 2"),
    ("monitorapp/monitors/new_store.py", b"x = 1\x00\n", "monitorapp/monitors/new_store.py"),
    ("monitorapp/deep.py", b"x = " + b"(" * 300 + b")" * 300 + b"\n", "monitorapp/deep.py"),
])
def test_a_release_with_python_this_python_cannot_compile_is_refused(tmp_path, rel, source, where):
    """A typo, or syntax of a newer Python: it would fail at the restart, maybe in main.py
    itself, where the crash guard is. Compiled, never run."""
    with pytest.raises(upd.UpdateError) as exc:
        upd.check_zip(zip_file(tmp_path, make_zip({**NEW, rel: source})), "1.2.0")
    assert str(exc.value).startswith(f"Version 1.2.0 has a file this PC's Python can't run ({where}")


def test_python_that_compiles_is_never_run_and_tests_are_not_compiled(tmp_path):
    marker = tmp_path / "ran"
    files = {**NEW, "monitorapp/app.py": f"open({str(marker)!r}, 'w').write('x')\n".encode(),
             "tests/test_fixture.py": b"this is not python (a test fixture)\n"}
    assert upd.check_zip(zip_file(tmp_path, make_zip(files)), "1.2.0").version == "1.2.0"
    assert not marker.exists()


@pytest.mark.parametrize("missing", upd.REQUIRED_FILES)
def test_a_zip_without_a_file_monitorapp_needs_is_refused(tmp_path, missing):
    files = {k: v for k, v in NEW.items() if k != missing}
    with pytest.raises(upd.UpdateError, match=re.escape(f"{missing} is missing")):
        upd.check_zip(zip_file(tmp_path, make_zip(files)), "1.2.0")


@pytest.mark.parametrize("init, expected", [
    (init_py("1.3.0"), "version 1.3.0, not 1.2.0"),
    (init_py("1.1.0"), "version 1.1.0, not 1.2.0"),
    (b"# __version__ = '1.2.0'\n", "version ?, not 1.2.0"),
    (b"import os\n__version__ = os.environ['V']\n", "version ?, not 1.2.0"),
    (b"\xff\xfe\x00", "version ?, not 1.2.0"),
    (init_py("v1.2.0"), "version ?, not 1.2.0"),  # main.py and after_start compare the plain text
    (init_py("1.02.0"), "version ?, not 1.2.0"),
    (init_py("\u0661.2.0"), "version ?, not 1.2.0"),
    (init_py("1.2.0") + b'__version__ = "1.1.0"\n', "version ?, not 1.2.0"),  # the last one wins when run
    (b'"""\n__version__ = "1.2.0"\n"""\n__version__ = "1.1.0"\n', "version 1.1.0, not 1.2.0"),
    (b'__version__ = "1.2.0"\nif True:\n    __version__ = "1.1.0"\n', "version ?, not 1.2.0"),
    (b'__version__ = "1.2.0"\nglobals().update(x=1)\nfrom os import sep as __version__\n', "version ?"),
    (b'__version__: str = "1.2.0"\n', "version ?, not 1.2.0"),
])
def test_the_version_inside_must_be_the_tags(tmp_path, init, expected):
    with pytest.raises(upd.UpdateError, match=re.escape(expected)):
        upd.check_zip(zip_file(tmp_path, make_zip({**NEW, "monitorapp/__init__.py": init})), "1.2.0")


def test_the_zip_caps_and_damage(tmp_path, monkeypatch):
    path = zip_file(tmp_path, make_zip(NEW))
    monkeypatch.setattr(upd, "MAX_FILES", len(NEW))
    with pytest.raises(upd.UpdateError, match="more than"):  # + the top folder entry
        upd.check_zip(path, "1.2.0")
    monkeypatch.setattr(upd, "MAX_FILES", 5000)
    monkeypatch.setattr(upd, "MAX_UNPACKED", sum(len(v) for v in NEW.values()) - 1)
    with pytest.raises(upd.UpdateError, match="MB unpacked"):
        upd.check_zip(path, "1.2.0")
    monkeypatch.setattr(upd, "MAX_UNPACKED", 100 * 1024 * 1024)
    with pytest.raises(upd.UpdateError, match="not a valid zip"):
        upd.check_zip(zip_file(tmp_path, b"PK\x03\x04 not really"), "1.2.0")
    # A flipped byte in a stored (uncompressed) file: its CRC no longer matches.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for rel, data in {**NEW, "docs/stored.md": b"B" * 64}.items():
            zf.writestr(f"{TOP}/{rel}", data)
    raw = bytearray(buf.getvalue())
    raw[raw.index(b"B" * 64)] ^= 1
    with pytest.raises(upd.UpdateError, match="damaged"):
        upd.check_zip(zip_file(tmp_path, bytes(raw)), "1.2.0")


def test_a_release_of_this_repo_passes_the_checks_and_changes_only_what_differs(tmp_path):
    """The real files (as git would put them in the zipball) pass every rule, and an
    install over an identical copy changes nothing but the version."""
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("needs git and a clone of this repo")
    files = {rel: (REPO_ROOT / rel).read_bytes() for rel in out.decode().split("\0")
             if rel and (REPO_ROOT / rel).is_file()}
    copy = tmp_path / "copy"
    write_tree(copy, files)
    bumped = re.sub(rb'__version__ = "[^"]+"', b'__version__ = "99.0.0"', files["monitorapp/__init__.py"])
    bundle = upd.check_zip(zip_file(tmp_path, make_zip({**files, "monitorapp/__init__.py": bumped})), "99.0.0")
    plan = upd.plan_install(bundle, copy, copy / "data")
    assert (plan.write, plan.delete, plan.added) == (["monitorapp/__init__.py"], [], [])
    assert plan.unchanged == len(files) - 1  # run.bat included: never rewritten while it runs


# =====================================================================================
# installing
# =====================================================================================
def test_an_update_installs_the_new_files_and_leaves_everything_else_alone(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip(NEW)
    before = tree(app_dir)
    run_bat, readme = os.stat(app_dir / "run.bat"), os.stat(app_dir / "README.md")
    order: list[str] = []
    u = make_updater(app_dir)
    u.stop_monitors = lambda: order.append("stopped with app.py " + (app_dir / "monitorapp/app.py").read_text())
    status = install_and_wait(u)

    assert status["install"]["state"] == "restarting" and status["install"]["error"] is None
    assert order == ["stopped with app.py " + OLD["monitorapp/app.py"].decode()]  # stopped before any change
    after = tree(app_dir)
    for rel, data in NEW.items():
        assert after[rel] == data, rel
    # Removed from the release: gone, but only under monitorapp/, tests/ and docs/.
    assert "monitorapp/monitors/old_store.py" not in after and "tests/test_old.py" not in after
    for rel, data in USER_FILES.items():  # data/, .venv, venv, the user's own file, __pycache__
        assert after[rel] == data, rel
    assert set(after) - set(NEW) - set(USER_FILES) == {
        p for p in after if p.startswith("data/updates/") or p == "data/update.json"}
    # Identical files were not rewritten (run.bat may be running).
    for path, st in ((app_dir / "run.bat", run_bat), (app_dir / "README.md", readme)):
        assert (os.stat(path).st_ino, os.stat(path).st_mtime_ns) == (st.st_ino, st.st_mtime_ns)
    if os.name != "nt":
        assert os.stat(app_dir / "run.sh").st_mode & 0o111
    # The backup holds every file that was overwritten or deleted, and nothing else.
    backup = app_dir / "data" / "updates" / "backup-1.1.0"
    assert tree(backup / "files") == {rel: before[rel] for rel in (
        "monitorapp/__init__.py", "monitorapp/app.py", "monitorapp/monitors/old_store.py", "tests/test_old.py")}
    manifest = json.loads((backup / "backup.json").read_text())
    assert sorted(manifest["added"]) == ["docs/UPDATES.md", "monitorapp/extras/helper.py",
                                         "monitorapp/monitors/new_store.py"]
    assert manifest["dirs_added"] == ["monitorapp/extras"]
    pending = json.loads((app_dir / "data" / "updates" / "pending.json").read_text())
    assert {k: pending[k] for k in ("from", "to", "backup", "state")} == {
        "from": "1.1.0", "to": "1.2.0", "backup": "backup-1.1.0", "state": "installed"}
    assert not list((app_dir / "data" / "updates").glob("*.zip*"))  # the download is deleted


def record_fsyncs(monkeypatch) -> list:
    """os.fsync, recording the path of each file or folder it syncs (Linux: /proc)."""
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("needs /proc to see what a file descriptor is")
    events: list = []
    real_fsync = os.fsync

    def fsync(fd):
        events.append(("fsync", os.path.realpath(f"/proc/self/fd/{fd}")))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return events


def test_the_backup_is_on_the_disk_before_pending_json_says_installing(gh, app_dir, monkeypatch):
    """A power cut mid-install is what the backup is for: its files, backup.json and the
    folders that hold them are synced before pending.json becomes "installing"."""
    gh.zips["v1.2.0"] = make_zip(NEW)
    events = record_fsyncs(monkeypatch)
    real_write_json = upd.write_json

    def write_json(path, data):
        if path.name == "pending.json":
            events.append(("pending", data["state"]))
        return real_write_json(path, data)

    monkeypatch.setattr(upd, "write_json", write_json)
    assert install_and_wait(make_updater(app_dir))["install"]["state"] == "restarting"
    installing = events.index(("pending", "installing"))
    synced = {path for kind, path in events[:installing] if kind == "fsync"}
    backup = (app_dir / "data" / "updates" / "backup-1.1.0").resolve()
    files = [p for p in backup.rglob("*") if p.is_file() and p.name != "backup.json"]
    assert len(files) == 4  # 2 replaced, 2 deleted
    assert {str(p) for p in files} <= synced
    assert any(p.startswith(str(backup / ".backup.json.")) for p in synced)  # its temp file, then renamed
    folders = {str(backup), str(backup.parent), str(backup / "files"), str(backup / "files" / "monitorapp"),
               str(backup / "files" / "monitorapp" / "monitors"), str(backup / "files" / "tests")}
    assert folders <= synced


def test_the_crash_guard_syncs_pending_json(tmp_path, monkeypatch):
    main_mod = load_main_py()
    (tmp_path / "updates").mkdir()
    events = record_fsyncs(monkeypatch)
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda src, dst: (events.append(("replace", str(dst))),
                                                         real_replace(src, dst))[1])
    main_mod._write_pending(tmp_path, {"from": "1.1.0", "to": "1.2.0", "state": "restoring"})
    note = (tmp_path / "updates" / "pending.json").resolve()
    assert json.loads(note.read_text())["state"] == "restoring"
    assert [kind for kind, _ in events] == ["fsync", "replace", "fsync"]
    assert events[0][1].startswith(str(note.parent / ".pending.json."))  # the temp file, before the rename
    assert events[2][1] == str(note.parent)  # then the folder, so the rename itself is kept


def test_release_entries_for_data_venv_and_git_are_never_installed(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip(NEW, extra=[(f"{TOP}/data/settings.json", b'{"discord_webhook": ""}'),
                                             (f"{TOP}/.venv/pyvenv.cfg", b"evil"),
                                             (f"{TOP}/.git/hooks/post-merge", b"evil")])
    assert install_and_wait(make_updater(app_dir))["install"]["state"] == "restarting"
    after = tree(app_dir)
    assert after["data/settings.json"] == USER_FILES["data/settings.json"]
    assert after[".venv/pyvenv.cfg"] == USER_FILES[".venv/pyvenv.cfg"] and not (app_dir / ".git").exists()


@pytest.mark.parametrize("fail", ["write 1", "write 3", "write last", "remove 1", "remove last"])
def test_an_install_that_fails_halfway_puts_everything_back(gh, app_dir, monkeypatch, fail):
    gh.zips["v1.2.0"] = make_zip(NEW)
    what, nth = fail.split()
    calls = {"write": 0, "remove": 0}
    n_writes = 5  # new or changed files in NEW
    n_removes = 2
    target = {"write": n_writes, "remove": n_removes}[what] if nth == "last" else int(nth)
    real_write, real_remove = upd._write_file, upd._remove

    def write(path, data, executable):
        calls["write"] += 1
        if what == "write" and calls["write"] == target:
            raise OSError(28, "No space left on device")
        return real_write(path, data, executable)

    def remove(path):
        if what == "remove" and path.parent.name in ("monitors", "tests") and path.suffix == ".py" \
                and not path.name.startswith("new"):
            calls["remove"] += 1
            if calls["remove"] == target:
                raise PermissionError(13, "Access is denied")
        return real_remove(path)

    monkeypatch.setattr(upd, "_write_file", write)
    monkeypatch.setattr(upd, "_remove", remove)
    before = tree(app_dir, skip=("data/",))
    u = make_updater(app_dir)
    status = install_and_wait(u)
    assert tree(app_dir, skip=("data/",)) == before  # byte for byte, added files and folders gone
    assert not (app_dir / "monitorapp" / "extras").exists()
    result = status["last_result"]
    assert result["ok"] is False and (result["from"], result["to"]) == ("1.1.0", "1.2.0")
    assert result["message"].startswith("Update failed: Couldn't ")
    assert result["message"].endswith(". Nothing was changed.")
    assert ("No space left on device" if what == "write" else "Access is denied") in result["message"]
    assert not (app_dir / "data" / "updates" / "pending.json").exists()  # nothing for main.py to undo
    assert status["install"]["state"] == "restarting"  # the monitors were stopped: start again


def test_a_bad_download_fails_before_anything_is_stopped_or_changed(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip({**NEW, "monitorapp/__init__.py": init_py("1.3.0")})
    before = tree(app_dir)
    u = make_updater(app_dir)
    u.stop_monitors = lambda: pytest.fail("the monitors must keep running")
    status = install_and_wait(u)
    assert status["install"]["state"] == "failed"
    assert status["install"]["error"] == ("Update failed: The download doesn't look like a MonitorApp release "
                                          "(it says it is version 1.3.0, not 1.2.0). Nothing was changed.")
    assert tree(app_dir, skip=("data/update",)) == {k: v for k, v in before.items()
                                                    if not k.startswith("data/update")}
    assert not list((app_dir / "data" / "updates").glob("*.zip*")) and not list(
        (app_dir / "data" / "updates").glob("backup-*"))
    # It can be tried again.
    gh.zips["v1.2.0"] = make_zip(NEW)
    u.stop_monitors = lambda: None
    assert install_and_wait(u)["install"]["state"] == "restarting"


def test_quitting_before_the_files_change_cancels_the_install(gh, app_dir, monkeypatch):
    gh.zips["v1.2.0"] = make_zip(NEW)
    before = tree(app_dir, skip=("data/",))
    u = make_updater(app_dir)
    u.stop_monitors = lambda: pytest.fail("quitting stops the monitors itself")
    real_check = upd.check_zip

    def check_then_quit(path, version):
        bundle = real_check(path, version)
        u.close()  # Quit while the download was being checked
        return bundle

    monkeypatch.setattr(upd, "check_zip", check_then_quit)
    status = install_and_wait(u)
    assert status["install"] == {"state": "failed", "progress": None,
                                 "error": "Update failed: MonitorApp was closed. Nothing was changed."}
    assert tree(app_dir, skip=("data/",)) == before


def test_something_in_the_way_of_a_new_file_stops_the_update(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip(NEW)
    (app_dir / "monitorapp" / "extras").write_text("a file where the new folder goes")
    u = make_updater(app_dir)
    u.stop_monitors = lambda: pytest.fail("the monitors must keep running")
    status = install_and_wait(u)
    assert status["install"]["state"] == "failed" and "monitorapp/extras is in the way" in status["install"]["error"]


MINE = {"tax-return-2025.pdf": b"%PDF-1.7 mine", "photos/holiday.jpg": b"\xff\xd8 mine"}


@pytest.mark.parametrize("kind", ["symlink", "junction", "bind mount"])
def test_old_files_are_never_removed_through_a_link_junction_or_mount(gh, app_dir, tmp_path, monkeypatch, kind):
    """docs/archive leads to the user's own folder somewhere else. A junction (Windows)
    isn't a link to os.path.islink and a bind mount (Linux) from the same disk looks
    like a plain folder: both are stood in for here by a plain folder the checks are
    told about, as the real ones can't be made in a test."""
    gh.zips["v1.2.0"] = make_zip(NEW)
    archive = app_dir / "docs" / "archive"
    mine = tmp_path / "My Documents"
    write_tree(mine, MINE)
    if kind == "symlink":
        archive.symlink_to(mine, target_is_directory=True)
    else:
        write_tree(archive, MINE)
        real = os.path.normcase(os.path.realpath(archive))
        if kind == "junction":
            monkeypatch.setattr(upd, "_is_junction", lambda p: os.path.normcase(os.path.realpath(p)) == real)
        else:
            real_mounts = upd._mount_points
            monkeypatch.setattr(upd, "_mount_points", lambda: real_mounts() | {real})
    u = make_updater(app_dir)
    status = install_and_wait(u)
    assert status["install"]["state"] == "restarting"
    assert tree(mine) == MINE and (kind == "symlink" or tree(archive) == MINE)
    assert "monitorapp/monitors/old_store.py" not in tree(app_dir)  # the release's own stale files still go
    manifest = json.loads((app_dir / "data" / "updates" / "backup-1.1.0" / "backup.json").read_text())
    assert not [rel for rel in manifest["deleted"] if rel.startswith("docs/archive")]

    # A release with a file in there stops before anything changes.
    gh.zips["v1.3.0"] = make_zip({**NEW, "monitorapp/__init__.py": init_py("1.3.0"), "docs/archive/x.md": b"x"})
    gh.release, gh.etag = release_json("v1.3.0"), '"release-2"'
    u = make_updater(app_dir, current="1.2.0")
    u.stop_monitors = lambda: pytest.fail("the monitors must keep running")
    status = install_and_wait(u, "1.3.0")
    assert status["install"]["state"] == "failed" and "docs/archive is in the way" in status["install"]["error"]
    assert tree(mine) == MINE and not (mine / "x.md").exists()


def case_sensitive(folder: Path) -> bool:
    (folder / "Case-Probe").write_text("x")
    try:
        return not (folder / "case-probe").exists()
    finally:
        (folder / "Case-Probe").unlink()


def test_a_file_renamed_only_in_case_does_not_keep_its_old_name(gh, app_dir):
    """On a case-sensitive disk (Linux) the old name is a stale file: a removed plugin
    must not keep loading. On Windows and macOS the old name goes before the new one is
    written, so the file gets the release's name (Python's imports check the case)."""
    write_tree(app_dir, {"monitorapp/monitors/OldStore.py": b"# store\n"})
    gh.zips["v1.2.0"] = make_zip({**NEW, "monitorapp/monitors/oldstore.py": b"# store\n"})
    assert install_and_wait(make_updater(app_dir))["install"]["state"] == "restarting"
    names = os.listdir(app_dir / "monitorapp" / "monitors")
    assert "oldstore.py" in names and "OldStore.py" not in names
    assert (app_dir / "monitorapp" / "monitors" / "oldstore.py").read_bytes() == b"# store\n"
    manifest = json.loads((app_dir / "data" / "updates" / "backup-1.1.0" / "backup.json").read_text())
    assert "monitorapp/monitors/OldStore.py" in manifest["deleted"]
    assert "monitorapp/monitors/oldstore.py" in manifest["added"]
    if not case_sensitive(app_dir):  # Windows / macOS: one file, same bytes, new name
        assert (app_dir / "data/updates/backup-1.1.0/files/monitorapp/monitors/OldStore.py").exists()


def simulate_case_insensitive(monkeypatch, root: Path) -> None:
    """Make ``root`` behave like a Windows or macOS disk in this process: a name finds a
    file whatever its case, and replacing a file keeps the name it had (the worst case)."""
    top = str(root)
    real_lstat, real_listdir = os.lstat, os.listdir

    def actual(path):
        if isinstance(path, int):
            return path
        p = os.fspath(path)
        if not isinstance(p, str) or not p.startswith(top + os.sep):
            return path
        cur = top
        for part in p[len(top) + 1:].split(os.sep):
            nxt = os.path.join(cur, part)
            try:
                real_lstat(nxt)
            except OSError:
                try:
                    same = [n for n in real_listdir(cur) if n.casefold() == part.casefold()]
                except OSError:
                    same = []
                nxt = os.path.join(cur, same[0]) if same else nxt
            cur = nxt
        return cur

    def wrap(fn, *positions):
        def mapped(*args, **kw):
            args = list(args)
            for i in positions:
                if i < len(args):
                    args[i] = actual(args[i])
            return fn(*args, **kw)
        return mapped

    import builtins
    for name in ("stat", "lstat", "remove", "unlink"):
        monkeypatch.setattr(os, name, wrap(getattr(os, name), 0))
    monkeypatch.setattr(os, "replace", wrap(os.replace, 0, 1))
    monkeypatch.setattr(io, "open", wrap(io.open, 0))
    monkeypatch.setattr(builtins, "open", wrap(builtins.open, 0))


@pytest.mark.parametrize("fail", [False, True])
def test_a_case_only_rename_on_a_disk_that_ignores_case(gh, app_dir, monkeypatch, fail):
    write_tree(app_dir, {"monitorapp/monitors/OldStore.py": b"# store\n"})
    gh.zips["v1.2.0"] = make_zip({**NEW, "monitorapp/monitors/oldstore.py": b"# store\n"})
    before = tree(app_dir, skip=("data/",))
    if fail:  # the last write fails: everything goes back, the old name included
        real_write = upd._write_file
        monkeypatch.setattr(upd, "_write_file", lambda path, data, ex: (_ for _ in ()).throw(OSError(28, "Disk full"))
                            if path.name == "__init__.py" else real_write(path, data, ex))
    u = make_updater(app_dir)
    assert u.check()["available"]
    simulate_case_insensitive(monkeypatch, app_dir)
    assert (app_dir / "monitorapp" / "monitors" / "OLDSTORE.PY").exists()  # the simulation works
    restarted = threading.Event()
    u.on_restart = restarted.set
    u.install("1.2.0")
    wait_for(restarted.is_set, timeout=15)
    monkeypatch.undo()
    names = os.listdir(app_dir / "monitorapp" / "monitors")
    if fail:
        assert "OldStore.py" in names and "oldstore.py" not in names
        assert tree(app_dir, skip=("data/",)) == before
    else:
        assert "oldstore.py" in names and "OldStore.py" not in names


def test_a_download_or_check_that_trickles_is_stopped(gh, tmp_path, monkeypatch):
    gh.zips["v1.2.0"] = make_zip(NEW)
    gh.drip = 0.1
    monkeypatch.setattr(upd, "DOWNLOAD_DEADLINE_S", 0.5)
    started = time.monotonic()
    with pytest.raises(upd.UpdateError, match="too slow and was stopped"):
        upd.download("v1.2.0", tmp_path)
    assert time.monotonic() - started < 5 and list(tmp_path.iterdir()) == []
    body = json.dumps(release_json(body="x" * 5000)).encode()
    gh.latest_reply = (200, {"Content-Type": "application/json", "Content-Length": str(len(body))}, body)
    monkeypatch.setattr(upd, "CHECK_DEADLINE_S", 0.5)
    with pytest.raises(upd.UpdateError, match="didn't answer in time"):
        upd.fetch_latest()


def test_a_server_that_sends_a_byte_at_a_time_is_stopped_at_the_deadline(gh, tmp_path, monkeypatch):
    """Each byte restarts the socket's timeout, so only the deadline can stop it: it must
    be looked at after every byte that arrives, not once 64 KiB have come in."""
    gh.drip, gh.drip_size = 0.2, 1  # 60 bytes take 12 s
    gh.zips["v1.2.0"] = b"z" * 60
    monkeypatch.setattr(upd, "DOWNLOAD_DEADLINE_S", 1.0)
    started = time.monotonic()
    with pytest.raises(upd.UpdateError, match="The download was too slow and was stopped after"):
        upd.download("v1.2.0", tmp_path)
    assert 0.9 < time.monotonic() - started < 4 and list(tmp_path.iterdir()) == []
    body = b'{"tag_name": "v1.2.0", "body": "' + b"x" * 30 + b'"}'
    gh.latest_reply = (200, {"Content-Type": "application/json", "Content-Length": str(len(body))}, body)
    monkeypatch.setattr(upd, "CHECK_DEADLINE_S", 1.0)
    started = time.monotonic()
    with pytest.raises(upd.UpdateError) as exc:
        upd.fetch_latest()
    assert str(exc.value) == "GitHub didn't answer in time. Try again in a minute."
    assert 0.9 < time.monotonic() - started < 4


def test_a_git_clone_is_not_updated(gh, app_dir, monkeypatch):
    gh.zips["v1.2.0"] = make_zip(NEW)
    u = make_updater(app_dir)
    u.check()
    (app_dir / ".git").mkdir()
    status = u.status()
    assert (status["can_install"], status["cannot_install_reason"]) == (
        False, "You're running from a git clone. Run git pull to update.")
    with pytest.raises(ApiError) as exc:
        u.install("1.2.0")
    assert exc.value.status == 409 and str(exc.value) == upd.GIT_CLONE
    (app_dir / ".git").rmdir()
    assert u.status()["can_install"] is True
    assert u.status(remote=True)["cannot_install_reason"] == "Install updates on the computer running MonitorApp."
    assert gh.paths() == [f"/repos/{REPO}/releases/latest"]  # nothing was downloaded


def test_only_the_available_latest_can_be_installed_once(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip(NEW)
    u = make_updater(app_dir)
    for version in ("1.2.0", None, "v1.3.0", "1.1.0"):
        with pytest.raises(ApiError):
            u.install(version)  # before a check nothing is known; then only 1.2.0
        u.check()
    hold = threading.Event()
    u.stop_monitors = lambda: hold.wait(5)
    u.install("v1.2.0")
    with pytest.raises(ApiError, match="already being installed") as exc:
        u.install("1.2.0")
    assert exc.value.status == 409
    hold.set()
    wait_for(lambda: u.status()["install"]["state"] == "restarting", timeout=10)


# =====================================================================================
# after the restart
# =====================================================================================
def pending(app_dir: Path) -> dict:
    return json.loads((app_dir / "data" / "updates" / "pending.json").read_text())


def test_after_the_restart_the_update_is_reported_and_older_backups_go(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip(NEW)
    install_and_wait(make_updater(app_dir))
    updates = app_dir / "data" / "updates"
    old = updates / "backup-1.0.0"
    old.mkdir()
    os.utime(old, (1, 1))
    (updates / "v1.1.5.zip.part").write_bytes(b"left over")

    events: list = []
    new = make_updater(app_dir, current="1.2.0", publish=lambda e, d: events.append(d))
    result = new.after_start()
    assert result == {"ok": True, "from": "1.1.0", "to": "1.2.0", "message": "Updated to 1.2.0"}
    assert new.status()["last_result"] == result and events[-1]["last_result"] == result
    assert pending(app_dir)["state"] == "done"
    assert sorted(p.name for p in updates.iterdir()) == ["backup-1.1.0", "pending.json"]
    assert new.after_start() is None  # once
    assert new.dismiss_result()["last_result"] is None
    assert make_updater(app_dir, current="1.2.0").status()["last_result"] is None


def test_an_update_that_did_not_finish_is_reported(gh, app_dir):
    gh.zips["v1.2.0"] = make_zip(NEW)
    install_and_wait(make_updater(app_dir))
    result = make_updater(app_dir, current="1.1.0").after_start()  # still the old version running
    assert result["ok"] is False and result["message"] == "The update to 1.2.0 didn't finish. MonitorApp is on 1.1.0."


def test_nothing_to_report_cleans_up_a_cut_off_download(app_dir):
    updates = app_dir / "data" / "updates"
    updates.mkdir(parents=True)
    (updates / "v1.2.0.zip.part").write_bytes(b"x")
    u = make_updater(app_dir)
    assert u.after_start() is None and list(updates.iterdir()) == []


# =====================================================================================
# main.py: the crash guard (in a subprocess, on a copy with a fake monitorapp)
# =====================================================================================
GOOD_APP = b'''import json, os
from pathlib import Path
from monitorapp import __version__


def main(argv=None):
    mark = Path(os.environ["MARK"])
    runs = json.loads(mark.read_text()) if mark.exists() else []
    runs.append({"version": __version__, "argv": argv, "launcher": os.environ.get("MONITORAPP_LAUNCHER")})
    mark.write_text(json.dumps(runs))
    return 0
'''
BROKEN_APP = b'raise RuntimeError("boom: 1.2.0 is broken")\n'


@pytest.fixture
def guarded(tmp_path):
    """An app folder with the real main.py and a fake monitorapp 1.1.0 that records
    each start in $MARK; the release (1.2.0) has a monitorapp that can't even import."""
    root = tmp_path / "app"
    files = {**OLD, "main.py": (REPO_ROOT / "main.py").read_bytes(), "monitorapp/app.py": GOOD_APP}
    write_tree(root, files)
    write_tree(root, USER_FILES)
    release = {k: v for k, v in files.items() if k != "monitorapp/monitors/old_store.py"}
    release.update({"monitorapp/__init__.py": init_py("1.2.0"), "monitorapp/app.py": BROKEN_APP,
                    "monitorapp/extras/helper.py": b"# new\n"})
    mark = tmp_path / "runs.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MONITORAPP", "PYTHON"))}
    env.update(MARK=str(mark), MONITORAPP_LAUNCHER="1", PYTHONDONTWRITEBYTECODE="1")
    return SimpleNamespace(root=root, data=root / "data", files=files, zip=make_zip(release), mark=mark, env=env,
                           runs=lambda: json.loads(mark.read_text()) if mark.exists() else [])


def run_main(g, *args, launcher: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(g.env)
    if not launcher:
        env.pop("MONITORAPP_LAUNCHER")
    return subprocess.run([sys.executable, str(g.root / "main.py"), "--no-window", *args], cwd=cwd or g.root,
                          env=env, capture_output=True, text=True, timeout=60)


def test_a_new_version_that_does_not_start_is_rolled_back_once(gh, guarded):
    gh.zips["v1.2.0"] = guarded.zip
    before = tree(guarded.root, skip=("data/",))
    assert install_and_wait(make_updater(guarded.root))["install"]["state"] == "restarting"
    assert (guarded.root / "monitorapp" / "app.py").read_bytes() == BROKEN_APP

    proc = run_main(guarded)  # run.bat / run.sh start it again: 1.2.0 fails to import
    assert proc.returncode == upd.RESTART_EXIT_CODE, proc.stderr  # ... so the launcher starts the old one again
    assert "boom: 1.2.0 is broken" in proc.stderr and guarded.runs() == []
    assert "MonitorApp 1.2.0 didn't start. Putting 1.1.0 back..." in proc.stdout
    assert tree(guarded.root, skip=("data/",)) == before
    state = pending(guarded.root)
    assert state["state"] == "rolled_back" and "boom" in state["error"]
    assert state["message"] == "Version 1.2.0 didn't start, so MonitorApp went back to 1.1.0."

    proc = run_main(guarded)
    assert proc.returncode == 0 and [r["version"] for r in guarded.runs()] == ["1.1.0"]
    # The old version's updater shows the message once its server is up.
    result = make_updater(guarded.root).after_start()
    assert result == {"ok": False, "from": "1.1.0", "to": "1.2.0",
                      "message": "Version 1.2.0 didn't start, so MonitorApp went back to 1.1.0."}


def test_a_rollback_that_fails_partway_is_tried_again_at_every_start(gh, guarded):
    """A file can't be put back yet (on Windows: held open by antivirus; here a folder is
    in its place): pending.json stays "restoring", the version file is still the new
    one's (it goes back last), and each start tries again until everything is back."""
    gh.zips["v1.2.0"] = guarded.zip
    before = tree(guarded.root, skip=("data/",))
    install_and_wait(make_updater(guarded.root))
    app_py = guarded.root / "monitorapp" / "app.py"
    app_py.unlink()
    (app_py / "held").mkdir(parents=True)  # can't be replaced

    proc = run_main(guarded)
    assert proc.returncode == 1 and "Putting 1.1.0 back" in proc.stdout and "tries again" in proc.stdout
    assert proc.stderr.count("Traceback") == 1
    state = pending(guarded.root)
    assert state["state"] == "restoring"
    assert state["message"] == "Version 1.2.0 didn't start, so MonitorApp went back to 1.1.0."
    assert (guarded.root / "monitorapp" / "__init__.py").read_bytes() == init_py("1.2.0")
    assert not list(guarded.root.rglob("*.restore-*.tmp"))

    proc = run_main(guarded)  # still held: tried again, then the error, no loop
    assert proc.returncode == 1 and proc.stdout.count("Putting 1.1.0 back") == 1
    assert pending(guarded.root)["state"] == "restoring" and guarded.runs() == []

    shutil.rmtree(app_py)  # let go
    proc = run_main(guarded)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [r["version"] for r in guarded.runs()] == ["1.1.0"]
    assert tree(guarded.root, skip=("data/",)) == before
    assert pending(guarded.root)["state"] == "rolled_back"
    assert make_updater(guarded.root).after_start()["message"] == \
        "Version 1.2.0 didn't start, so MonitorApp went back to 1.1.0."


@pytest.mark.parametrize("state", ["installing", "restoring"])
def test_an_unfinished_rollback_is_never_marked_done(gh, app_dir, state):
    """The old files couldn't all be put back before this start: the app tells the user,
    and keeps pending.json and the backup so that the next start tries again."""
    gh.zips["v1.2.0"] = make_zip(NEW)
    install_and_wait(make_updater(app_dir))
    data = pending(app_dir)
    (app_dir / "data" / "updates" / "pending.json").write_text(json.dumps({**data, "state": state}))
    result = make_updater(app_dir, current="1.2.0").after_start()
    assert result["ok"] is False and "couldn't be put back yet" in result["message"]
    assert "tries again the next time it starts" in result["message"]
    assert pending(app_dir)["state"] == state and (app_dir / "data" / "updates" / "backup-1.1.0").is_dir()


@pytest.mark.parametrize("state", ["installing", "restoring"])
def test_no_new_install_while_the_old_files_have_not_been_put_back(gh, app_dir, state):
    """A restore that failed leaves the app on mixed files: a new install would rebuild
    backup-1.1.0 (the only good copy) from them and lose its list of added files."""
    gh.zips["v1.2.0"] = make_zip(NEW)
    updates = app_dir / "data" / "updates"
    backup = updates / "backup-1.1.0"
    write_tree(backup, {"files/monitorapp/app.py": OLD["monitorapp/app.py"],
                        "backup.json": json.dumps({"from": "1.1.0", "to": "1.2.0", "replaced": ["monitorapp/app.py"],
                                                   "deleted": [], "added": ["monitorapp/extras/helper.py"],
                                                   "dirs_added": []}).encode()})
    (app_dir / "monitorapp" / "app.py").write_bytes(NEW["monitorapp/app.py"])  # half-updated
    write_tree(updates, {"pending.json": json.dumps(
        {"from": "1.1.0", "to": "1.2.0", "backup": "backup-1.1.0", "state": state}).encode()})
    kept = tree(backup)
    u = make_updater(app_dir)
    status = u.check()
    assert status["can_install"] is False
    assert status["cannot_install_reason"] == ("The last update didn't finish and some of the old files haven't "
                                               "been put back yet. Restart MonitorApp to put them back, then try "
                                               "again.")
    with pytest.raises(ApiError) as exc:
        u.install("1.2.0")
    assert exc.value.status == 409 and str(exc.value) == status["cannot_install_reason"]
    assert tree(backup) == kept and pending(app_dir)["state"] == state
    assert gh.paths() == [f"/repos/{REPO}/releases/latest"]  # nothing was downloaded

    # Even if it got that far, the backup that pending.json points to is never rebuilt.
    plan = upd.Plan(write=["monitorapp/app.py"])
    with pytest.raises(upd.UpdateError, match="haven't been put back yet"):
        upd.make_backup(plan, app_dir, updates, "1.1.0", "1.2.0")
    assert tree(backup) == kept

    # Once main.py has put everything back, installing works again.
    write_tree(updates, {"pending.json": json.dumps(
        {"from": "1.1.0", "to": "1.2.0", "backup": "backup-1.1.0", "state": "rolled_back"}).encode()})
    assert u.status()["can_install"] is True


def test_the_crash_guard_never_loops(guarded):
    (guarded.root / "monitorapp" / "app.py").write_bytes(BROKEN_APP)  # broken without an update
    proc = run_main(guarded)
    assert proc.returncode == 1 and "boom" in proc.stderr and "Putting" not in proc.stdout
    write_tree(guarded.data, {"updates/pending.json": json.dumps(
        {"from": "1.1.0", "to": "1.1.0", "backup": "backup-1.0.0", "state": "rolled_back"}).encode()})
    proc = run_main(guarded)  # already rolled back once: the error is shown, nothing restarts
    assert proc.returncode == 1 and "Putting" not in proc.stdout
    assert (guarded.root / "monitorapp" / "app.py").read_bytes() == BROKEN_APP


def test_a_job_for_the_running_copy_after_an_update_rolls_nothing_back_but_a_usage_error_does(gh, guarded):
    """The update installed, but the app was quit before it started again: pending.json
    stays "installed". --pair / --install-update then aren't the new version failing to
    start. A usage error (argparse exits with 2) still is: a new version may reject the
    options the old one was started with."""
    gh.zips["v1.2.0"] = guarded.zip
    install_and_wait(make_updater(guarded.root))
    # The real app as 1.2.0, so that its own argument parsing runs.
    shutil.copytree(REPO_ROOT / "monitorapp", guarded.root / "monitorapp", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__"))
    init = guarded.root / "monitorapp" / "__init__.py"
    init.write_text(re.sub(r'__version__ = "[^"]*"', '__version__ = "1.2.0"', init.read_text("utf-8")), "utf-8")
    after = tree(guarded.root, skip=("data/",))

    for args in (["--pair"], ["--install-update", "v1.2.0"]):
        proc = run_main(guarded, *args)
        assert proc.returncode in (1, 2), proc.stdout + proc.stderr
        assert "Putting" not in proc.stdout, (args, proc.stdout)
        assert pending(guarded.root)["state"] == "installed"
        assert tree(guarded.root, skip=("data/",)) == after

    proc = run_main(guarded, "--port", "not-a-number")
    assert "Putting 1.1.0 back" in proc.stdout, proc.stdout + proc.stderr
    assert pending(guarded.root)["state"] == "rolled_back"


def test_a_new_version_that_exits_with_an_error_before_it_is_up_is_still_rolled_back(gh, guarded):
    gh.zips["v1.2.0"] = guarded.zip
    before = tree(guarded.root, skip=("data/",))
    install_and_wait(make_updater(guarded.root))
    (guarded.root / "monitorapp" / "app.py").write_bytes(b"import sys\n\n\ndef main(argv=None):\n    sys.exit(2)\n")
    proc = run_main(guarded)
    assert proc.returncode == upd.RESTART_EXIT_CODE, proc.stdout + proc.stderr
    assert "MonitorApp 1.2.0 didn't start. Putting 1.1.0 back..." in proc.stdout
    assert tree(guarded.root, skip=("data/",)) == before
    assert pending(guarded.root)["state"] == "rolled_back"


@pytest.mark.parametrize("data_arg", ["--data-dir", "--data"])  # argparse takes a shortening too
def test_without_a_launcher_the_old_version_is_started_detached(gh, guarded, tmp_path, data_arg):
    """Started as "py main.py" from another folder, with a relative data folder: the
    guard finds that folder, and the copy it starts (in the app folder) gets it as an
    absolute path."""
    gh.zips["v1.2.0"] = guarded.zip
    install_and_wait(make_updater(guarded.root))
    proc = run_main(guarded, "--port", "8999", data_arg, "app/data", launcher=False, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    runs = wait_for(guarded.runs, timeout=20)
    assert runs[0]["version"] == "1.1.0" and runs[0]["launcher"] is None
    assert runs[0]["argv"] == ["--no-window", "--port", "8999", "--data-dir", str(guarded.data.resolve()),
                               "--after-update"]
    assert pending(guarded.root)["state"] == "rolled_back"


def test_an_install_cut_off_halfway_is_undone_at_the_next_start(gh, guarded, monkeypatch):
    """Power cut while files were being replaced: pending.json still says "installing"."""
    gh.zips["v1.2.0"] = guarded.zip
    before = tree(guarded.root, skip=("data/",))
    real_write, count = upd._write_file, [0]

    def write(path, data, executable):
        count[0] += 1
        if count[0] == 2:
            raise OSError(5, "Input/output error")
        return real_write(path, data, executable)

    def cannot_copy_back(src, dst):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(upd, "_write_file", write)
    monkeypatch.setattr(upd, "_copy_back", cannot_copy_back)
    status = install_and_wait(make_updater(guarded.root))
    assert "MonitorApp puts them back when it starts again" in status["last_result"]["message"]
    assert pending(guarded.root)["state"] == "installing" and tree(guarded.root, skip=("data/",)) != before

    proc = run_main(guarded)
    assert proc.returncode == 0, proc.stderr
    assert tree(guarded.root, skip=("data/",)) == before
    assert [r["version"] for r in guarded.runs()] == ["1.1.0"]
    assert pending(guarded.root)["message"] == "The update to 1.2.0 was interrupted, so MonitorApp went back to 1.1.0."


def load_main_py():
    spec = importlib.util.spec_from_file_location("monitorapp_main", REPO_ROOT / "main.py")
    main_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_mod)
    return main_mod


def test_the_data_folder_for_the_guard_and_the_next_copy(tmp_path, monkeypatch):
    main_mod = load_main_py()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MONITORAPP_DATA", raising=False)
    here = tmp_path.resolve()
    for argv, found in ([[], main_mod.ROOT / "data"], [["--data-dir", "d1"], here / "d1"],
                        [["--data-dir=d2"], here / "d2"], [["--data", "d3"], here / "d3"],
                        [["--d=d4", "--port", "9"], here / "d4"], [["--data-dir", "a", "--data-dir", "b"], here / "b"]):
        assert main_mod._data_dir(argv) == found
        assert main_mod.restart_args(argv, found)[-3:] == ["--data-dir", str(found), "--after-update"]
    assert main_mod.restart_args(["--port", "9", "--data", "x", "--after-update", "--browser"], here / "x") == [
        "--port", "9", "--browser", "--data-dir", str(here / "x"), "--after-update"]
    monkeypatch.setenv("MONITORAPP_DATA", "rel")
    assert main_mod._data_dir(["--port", "9"]) == here / "rel"
    assert app_mod._restart_args(["--d", "x", "--no-window"], here / "x") == main_mod.restart_args(
        ["--d", "x", "--no-window"], here / "x")


def test_the_guard_only_restores_inside_the_app_folder(tmp_path):
    spec = importlib.util.spec_from_file_location("monitorapp_main", REPO_ROOT / "main.py")
    main_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_mod)
    root, data = tmp_path / "app", tmp_path / "app" / "data"
    write_tree(root, {"monitorapp/__init__.py": init_py("1.2.0"), "data/settings.json": b"{}"})
    for bad in ("../outside.py", "/etc/passwd", "data/settings.json", ".venv/x", ".GIT/config", "a\\b", "c:x",
                "monitorapp//x", ""):
        backup = data / "updates" / "backup-1.1.0"
        write_tree(backup, {"backup.json": json.dumps({"replaced": [bad], "deleted": [], "added": []}).encode(),
                            f"files/{bad}" if bad and ".." not in bad and not bad.startswith("/") else "files/x": b""})
        with pytest.raises(ValueError):
            main_mod.restore(data, {"backup": "backup-1.1.0"}, root=root)
    for name in ("../backup", "backup-1.1.0/../../x", None, "data"):
        with pytest.raises(ValueError):
            main_mod.restore(data, {"backup": name}, root=root)
    assert (root / "data" / "settings.json").read_bytes() == b"{}" and not (tmp_path / "outside.py").exists()
    assert main_mod.disk_version(root) == "1.2.0"


# =====================================================================================
# the API
# =====================================================================================
@pytest.fixture
def api(eng, gh, app_dir):
    u = upd.Updater(eng.storage.dir, get_settings=eng.get_settings, publish=eng.bus.publish, log_fn=eng.bus.log,
                    app_root=app_dir, current="1.1.0")
    app = App(eng, updater=u)
    srv = start_local(app)
    yield SimpleNamespace(port=srv.server_address[1], u=u, eng=eng, app=app)
    stop_server(srv)


def test_the_update_api(api, gh):
    gh.zips["v1.2.0"] = make_zip(NEW)
    status, body = local_json(api.port, "GET", "/api/update")
    assert status == 200 and set(body) == STATUS_KEYS and body["latest"] is None and body["can_install"] is True
    assert call(api.port, "GET", "/api/update", app_header=False)[0] == 403
    assert call(api.port, "POST", "/api/update/check", None, {"Content-Type": "application/json"},
                app_header=False)[0] == 403
    status, body = local_json(api.port, "POST", "/api/update/check")
    assert status == 200 and body["available"] is True and body["latest"]["version"] == "1.2.0"
    assert local_json(api.port, "POST", "/api/update/skip", {"version": "1.2.0"})[1]["skipped"] == "1.2.0"
    assert local_json(api.port, "DELETE", "/api/update/skip")[1]["skipped"] is None
    assert local_json(api.port, "POST", "/api/update/skip", {"version": "x"})[0] == 400
    assert local_json(api.port, "POST", "/api/update/install", {"version": "1.3.0"})[0] == 409
    assert local_json(api.port, "POST", "/api/update/install", {})[0] == 400
    assert local_json(api.port, "POST", "/api/update/install", "1.2.0")[0] == 400
    restarted = threading.Event()
    api.u.on_restart = restarted.set
    status, body = local_json(api.port, "POST", "/api/update/install", {"version": "1.2.0"})
    assert status == 202 and body["install"]["state"] in upd.BUSY_STATES
    assert restarted.wait(15)
    assert local_json(api.port, "GET", "/api/update")[1]["install"]["state"] == "restarting"
    assert api.eng.bus.logs and any("Installed MonitorApp 1.2.0" in e["msg"] for e in api.eng.bus.logs)
    api.u._set_result(True, "1.1.0", "1.2.0", "Updated to 1.2.0")
    assert local_json(api.port, "POST", "/api/update/dismiss-result")[1]["last_result"] is None


def test_the_auto_check_setting_and_the_bootstrap(api):
    status, settings = local_json(api.port, "PUT", "/api/settings", {"update_check": False})
    assert status == 200 and settings["update_check"] is False
    assert local_json(api.port, "GET", "/api/update")[1]["auto_check"] is False
    assert json.loads((api.eng.storage.dir / "settings.json").read_text())["update_check"] is False
    boot = local_json(api.port, "GET", "/api/bootstrap")[1]
    assert boot["version"] == __version__ and set(boot["update"]) == STATUS_KEYS
    assert boot["update"]["auto_check"] is False and boot["update"]["can_install"] is True
    assert local_json(api.port, "PUT", "/api/settings", {"update_check": True})[1]["update_check"] is True


def test_a_phone_sees_updates_but_installs_only_on_the_pc(pc, gh):
    gh.zips["v1.2.0"] = make_zip(NEW)
    phone = paired(pc)
    sock, _, next_event = open_stream(phone)
    try:
        status, body = phone.json("POST", "/api/update/check")
        assert status == 200 and body["available"] is True
        assert (body["can_install"], body["cannot_install_reason"]) == (False, "Install updates on the computer running MonitorApp.")
        event, data = next_event()
        while event != "update" or data["checking"]:
            event, data = next_event()
        assert data["available"] is True and data["can_install"] is False
        assert data["cannot_install_reason"] == "Install updates on the computer running MonitorApp."
    finally:
        sock.close()
    assert phone.json("POST", "/api/update/install", {"version": "1.2.0"}) == (403, {"error": PC_ONLY})
    assert phone.json("GET", "/api/update")[1]["cannot_install_reason"] == "Install updates on the computer running MonitorApp."
    assert phone.json("GET", "/api/bootstrap")[1]["update"]["can_install"] is False
    assert phone.json("POST", "/api/update/skip", {"version": "1.2.0"})[1]["skipped"] == "1.2.0"
    assert phone.call("GET", "/api/update", app_header=False)[0] == 403
    assert [p for p in gh.paths() if "zipball" in p] == []
    # The PC's own dashboard (this repo is a git clone) says why it can't install.
    assert local_json(pc.local, "GET", "/api/update")[1]["cannot_install_reason"] == upd.GIT_CLONE


# =====================================================================================
# app.py: quitting, restarting and the window
# =====================================================================================
def start_app(args: list[str], result: dict) -> threading.Thread:
    thread = threading.Thread(target=lambda: result.setdefault("rc", app_mod.main(args)), daemon=True)
    thread.start()
    return thread


def ping(port: int) -> dict | None:
    try:
        status, _, body = call(port, "GET", "/api/ping")
    except OSError:
        return None
    return json.loads(body) if status == 200 else None


def test_the_app_restarts_into_the_new_version_and_the_window_reconnects(gh, app_dir, dummy, monkeypatch,
                                                                         tmp_path):
    gh.zips["v1.2.0"] = make_zip(NEW)
    monkeypatch.setattr(upd, "APP_ROOT", app_dir)
    monkeypatch.setenv("MONITORAPP_LAUNCHER", "1")
    windows: list[str] = []
    monkeypatch.setattr(app_mod, "open_app_window", lambda url, data_dir, theme=None: windows.append(url))
    data, port = tmp_path / "appdata", closed_port()
    args = ["--browser", "--port", str(port), "--data-dir", str(data)]

    result: dict = {}
    thread = start_app(args, result)
    wait_for(lambda: ping(port), timeout=10)
    status, tasks = local_json(port, "POST", "/api/tasks", {"type": "dummy_test", "config": {"url": "item-1"}})
    assert status == 200 and len(tasks) == 1
    assert local_json(port, "PUT", "/api/settings", {"default_delay_ms": 4321})[0] == 200
    assert local_json(port, "POST", "/api/update/check")[1]["available"] is True
    assert local_json(port, "POST", "/api/update/install", {"version": "1.2.0"})[0] == 202
    thread.join(20)
    assert result["rc"] == upd.RESTART_EXIT_CODE and windows == [f"http://127.0.0.1:{port}/"]
    assert json.loads((data / "updates" / "restart.json").read_text())["window"] == "browser"
    assert (app_dir / "monitorapp" / "__init__.py").read_bytes() == init_py("1.2.0")

    monkeypatch.setattr(upd, "__version__", "1.2.0")  # what the new package says
    result = {}
    thread = start_app(args, result)
    try:
        # The server answers before the rest of the start is done (after_start() marks the
        # update done just after, the window is decided later). restart.json goes last.
        restart_info = data / "updates" / "restart.json"
        wait_for(lambda: ping(port) and not restart_info.exists(), timeout=25)
        update = local_json(port, "GET", "/api/update")[1]
        assert update["last_result"] == {"ok": True, "from": "1.1.0", "to": "1.2.0", "message": "Updated to 1.2.0"}
        assert update["current"] == "1.2.0" and update["install"]["state"] == "idle"
        assert [t["id"] for t in local_json(port, "GET", "/api/tasks")[1]] == [tasks[0]["id"]]
        assert local_json(port, "GET", "/api/settings")[1]["default_delay_ms"] == 4321
        assert windows == [f"http://127.0.0.1:{port}/"]  # the open window reconnected: no second one
        assert json.loads((data / "updates" / "pending.json").read_text())["state"] == "done"
    finally:
        call(port, "POST", "/api/shutdown", None, MUTATE)
        thread.join(15)
    assert result["rc"] == 0


def test_without_a_launcher_the_app_starts_its_next_copy_itself(gh, app_dir, monkeypatch, tmp_path):
    gh.zips["v1.2.0"] = make_zip(NEW)
    monkeypatch.setattr(upd, "APP_ROOT", app_dir)
    monkeypatch.delenv("MONITORAPP_LAUNCHER", raising=False)
    started: list = []
    monkeypatch.setattr(app_mod.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    monkeypatch.chdir(tmp_path)  # started from another folder, with a relative data folder
    data, port = (tmp_path / "appdata").resolve(), closed_port()
    result: dict = {}
    thread = start_app(["--no-window", "--port", str(port), "--data", "appdata"], result)
    wait_for(lambda: ping(port), timeout=10)
    local_json(port, "POST", "/api/update/check")
    assert local_json(port, "POST", "/api/update/install", {"version": "1.2.0"})[0] == 202
    thread.join(20)
    assert result["rc"] == 0 and len(started) == 1
    cmd, kw = started[0]
    # The new copy starts in the app folder: the data folder goes to it as an absolute path.
    assert cmd == [sys.executable, str(app_mod.APP_ROOT / "main.py"), "--no-window",
                   "--port", str(port), "--data-dir", str(data), "--after-update"]
    assert kw["cwd"] == str(app_mod.APP_ROOT) and (kw.get("start_new_session") is True or os.name == "nt")
    assert json.loads((data / "updates" / "restart.json").read_text())["window"] == "none"


def test_after_an_update_the_new_copy_waits_for_the_old_one(tmp_path, dummy, monkeypatch):
    data, port = tmp_path / "data", closed_port()
    data.mkdir()
    lock = app_mod._lock_data_dir(data)  # the copy that is restarting, still saving
    opened: list = []
    monkeypatch.setattr(app_mod, "_open_running_copy", lambda d, a: opened.append(d) or 1)
    result: dict = {}
    thread = start_app(["--no-window", "--port", str(port), "--data-dir", str(data), "--after-update"], result)
    time.sleep(1.5)
    assert thread.is_alive() and refused(port) and opened == []
    lock.close()
    try:
        wait_for(lambda: ping(port), timeout=10)
    finally:
        call(port, "POST", "/api/shutdown", None, MUTATE)
        thread.join(15)
    assert result["rc"] == 0 and opened == []


# =====================================================================================
# the launchers
# =====================================================================================
FAKE_VENV_PYTHON = """#!/bin/sh
# Stands in for .venv/bin/python: pip calls are recorded, everything else runs Python.
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then echo "$*" >> "$PIP_LOG"; exit 0; fi
exec "{python}" "$@"
"""

FAKE_MAIN = """import os, sys
from pathlib import Path
log = Path(os.environ["RUN_LOG"])
runs = log.read_text().splitlines() if log.exists() else []
log.write_text("\\n".join(runs + [os.environ.get("MONITORAPP_LAUNCHER", "-") + " " + " ".join(sys.argv[1:])]) + "\\n")
codes = os.environ["EXIT_CODES"].split(",")
code = int(codes[len(runs)]) if len(runs) < len(codes) else 0
if len(runs) == 0:  # the update: run.sh is rewritten in place (worst case) and requirements change
    here = Path(__file__).parent
    (here / "run.sh").write_text("#!/bin/sh\\n" + "# a longer comment in the new version\\n" * 40
                                 + "echo NEW-RUN-SH-RAN; exit 99\\n")
    (here / "requirements.txt").write_text("curl_cffi>=0.11\\n")
sys.exit(code)
"""


@pytest.mark.skipif(os.name == "nt", reason="run.sh is for macOS / Linux")
@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("codes, runs, rc", [("75,0", 2, 0), ("75,75,5", 3, 5), ("1", 1, 1), ("0", 1, 0),
                                             ("3", 1, 3), ("134", 1, 134)])  # abort(): Windows 3, POSIX 134
def test_run_sh_starts_monitorapp_again_on_the_restart_code(tmp_path, shell, codes, runs, rc):
    if not shutil.which(shell):
        pytest.skip(f"no {shell}")
    root = tmp_path / "app"
    root.mkdir()
    shutil.copy2(REPO_ROOT / "run.sh", root / "run.sh")
    (root / "main.py").write_text(FAKE_MAIN)
    (root / "requirements.txt").write_text("curl_cffi>=0.10\n")
    venv = root / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text(FAKE_VENV_PYTHON.format(python=sys.executable))
    os.chmod(venv / "python", 0o755)
    shutil.copy2(root / "requirements.txt", root / ".venv" / "requirements.installed")
    env = {**os.environ, "RUN_LOG": str(tmp_path / "runs"), "PIP_LOG": str(tmp_path / "pip"), "EXIT_CODES": codes}
    env.pop("MONITORAPP_LAUNCHER", None)
    proc = subprocess.run([shell, str(root / "run.sh"), "--no-window", "--port", "9"], env=env, capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == rc, proc.stdout + proc.stderr
    assert "NEW-RUN-SH-RAN" not in proc.stdout  # the rewritten file was never read halfway
    assert (tmp_path / "runs").read_text().splitlines() == ["1 --no-window --port 9"] * runs
    pip = (tmp_path / "pip").read_text() if (tmp_path / "pip").exists() else ""
    # Every start checks pip works; after a restart a changed requirements.txt is installed.
    assert ("install" in pip) == (runs > 1)


def test_the_restart_code_is_the_same_everywhere_and_not_abort():
    main_mod = load_main_py()
    assert main_mod.RESTART_EXIT_CODE == upd.RESTART_EXIT_CODE == app_mod.RESTART_EXIT_CODE == 75
    assert '[ "$code" -eq 75 ]' in (REPO_ROOT / "run.sh").read_text()


def test_run_bat_starts_without_a_console_and_keeps_the_restart_line_for_the_console():
    raw = (REPO_ROOT / "run.bat").read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") and raw.endswith(b"\r\n")  # CRLF everywhere
    lines = raw.decode("ascii").split("\r\n")
    start = lines.index(":start")  # 1.2.0's run.bat comes back in here after the update
    # Without a console: pythonw.exe, started and left alone, and told that nobody restarts it
    # (1.2.0's run.bat set the variable before it came in through the start label).
    windowless = lines.index('start "" ".venv\\Scripts\\pythonw.exe" main.py %*')
    assert windowless > start and lines[windowless - 1] == 'set "MONITORAPP_LAUNCHER="'
    assert lines[windowless + 1] == "goto :eof"
    assert 'set "MONITORAPP_LAUNCHER=1"' not in lines[:windowless]
    # With a console (no pythonw.exe, or MONITORAPP_CONSOLE): as before.
    console = lines.index(":console")
    assert console > windowless and 'set "MONITORAPP_LAUNCHER=1"' in lines[console:]
    assert {"if defined MONITORAPP_CONSOLE goto console",
            'if not exist ".venv\\Scripts\\pythonw.exe" goto console'} <= set(lines[start:windowless])
    run = [i for i, line in enumerate(lines) if line.startswith('".venv\\Scripts\\python.exe" main.py %*')]
    assert len(run) == 1 and run[0] > console
    line = lines[run[0]]
    # Everything after Python is on its line, and it is only left by goto.
    assert "(if errorlevel 75 if not errorlevel 76 goto start)" in line and "pause" in line
    assert line.rstrip().endswith("goto :eof")
    rest = [x for x in lines[run[0] + 1:] if x.strip()]
    assert rest[0] == ":nopython"  # reached only by goto
    assert any(x.startswith("rem ") and "byte offset" in x for x in lines[:run[0]])


# =====================================================================================
# without a console window (run.bat starts pythonw.exe)
# =====================================================================================
def _as_pythonw(monkeypatch, exe="/MonitorApp/.venv/Scripts/PythonW.exe"):
    class StartupInfo:
        dwFlags = 0
        wShowWindow = 1

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", exe)
    monkeypatch.setattr(subprocess, "STARTUPINFO", StartupInfo, raising=False)
    monkeypatch.setattr(subprocess, "STARTF_USESHOWWINDOW", 1, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_CONSOLE", 0x10, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setenv("COMSPEC", r"C:\WINDOWS\system32\cmd.exe")


def test_without_a_console_the_next_copy_is_started_by_run_bat(app_dir, monkeypatch):
    main_mod = load_main_py()
    monkeypatch.setattr(upd, "APP_ROOT", app_dir)
    monkeypatch.setattr(app_mod, "APP_ROOT", app_dir)
    args = ["--port", "9", "--data-dir", "C:\\My Apps\\R&D\\data", "--data-dir", "C:\\R&D\\", "--after-update"]
    # With a console (py main.py): the same Python starts main.py, as before.
    for cmd, kw in (app_mod._next_copy(args), main_mod.next_copy(args, app_dir)):
        assert cmd[0] == sys.executable and cmd[2:] == args and "startupinfo" not in kw
    _as_pythonw(monkeypatch)
    assert app_mod._no_console() and main_mod.no_console()
    for cmd, kw in (app_mod._next_copy(args), main_mod.next_copy(args, app_dir)):
        # run.bat by its name alone (cmd.exe would drop the quotes around a path), from the app
        # folder; "&" never reaches cmd.exe outside quotes.
        assert cmd == ('C:\\WINDOWS\\system32\\cmd.exe /c run.bat --port 9 --data-dir "C:\\My Apps\\R&D\\data" '
                       '--data-dir "C:\\R&D\\\\" --after-update')
        assert kw["cwd"] == str(app_dir) and kw["creationflags"] == 0x210
        assert kw["startupinfo"].wShowWindow == 7 and kw["startupinfo"].dwFlags & 1  # minimised
    # No run.bat next to main.py (a copy of the code alone): pythonw.exe starts main.py itself.
    (app_dir / "run.bat").unlink()
    for cmd, kw in (app_mod._next_copy(args), main_mod.next_copy(args, app_dir)):
        assert cmd[0] == sys.executable and cmd[2:] == args and "startupinfo" not in kw
    monkeypatch.setattr(sys, "executable", "/MonitorApp/.venv/Scripts/python.exe")
    assert not app_mod._no_console() and not main_mod.no_console()


WITHOUT_CONSOLE = """import runpy, sys
sys.stdout = sys.stderr = None  # as under pythonw.exe
sys.argv = [sys.argv[1], *sys.argv[2:]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_without_a_console_output_and_crashes_go_to_console_log(tmp_path):
    data = tmp_path / "data"
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("MONITORAPP_LAUNCHER", None)

    def run(*args):
        return subprocess.run([sys.executable, "-c", WITHOUT_CONSOLE, str(REPO_ROOT / "main.py"),
                               "--data-dir", str(data), *args], env=env, capture_output=True, text=True, timeout=60)

    proc = run("--port", "not-a-number")  # argparse refuses it: exit code 2, with the reason on stderr
    assert proc.returncode == 2 and proc.stdout == "" and proc.stderr == ""
    log = data / "logs" / "console.log"
    text = log.read_text("utf-8")
    assert "MonitorApp started" in text and "--port" in text and "invalid int value" in text
    # The next start adds to the file; a file that got big is started over.
    assert run("--port", "x").returncode == 2
    assert log.read_text("utf-8").count("MonitorApp started") == 2
    log.write_bytes(b"x" * 1_000_001)
    assert run("--port", "x").returncode == 2
    text = log.read_text("utf-8")
    assert text.count("MonitorApp started") == 1 and "xxxx" not in text


def test_with_a_console_nothing_is_redirected(tmp_path, monkeypatch):
    main_mod = load_main_py()
    assert main_mod.console_log(tmp_path) is None and not (tmp_path / "logs").exists()
    # A data folder that can't be written: the app still starts, just without the file.
    monkeypatch.setattr(sys, "stdout", None)
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert main_mod.console_log(blocked) is None and sys.stdout is None


# =====================================================================================
# MonitorApp.exe: updates swap the .exe
# =====================================================================================
NEW_EXE = b"MZ" + b"new MonitorApp 1.2.0" * 100
OLD_EXE = b"MZ" + b"old MonitorApp 1.1.0" * 100


def exe_asset(data: bytes = NEW_EXE, aid: int = 77, **kw) -> dict:
    import hashlib
    return {"id": aid, "name": "MonitorApp.exe", "state": "uploaded", "size": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(), **kw}


@pytest.fixture
def exe_app(tmp_path, gh, monkeypatch):
    """MonitorApp.exe 1.1.0 with its data folder next to it; GitHub has 1.2.0's .exe.
    Running a downloaded .exe (--version-check) is faked: it 'says' what ``said`` holds."""
    folder = tmp_path / "My Apps"
    folder.mkdir()
    exe = folder / "MonitorApp.exe"
    exe.write_bytes(OLD_EXE)
    gh.release = release_json(assets=[{"id": 5, "name": "notes.txt", "size": 3}, exe_asset()])
    gh.assets[77] = NEW_EXE
    said = {"version": "1.2.0", "ran": []}

    def fake_version(path):
        said["ran"].append(Path(path).read_bytes())
        if said["version"] is None:
            raise upd.UpdateError("The new MonitorApp.exe didn't start (exit code 1). Antivirus may have blocked it")
        return said["version"]

    monkeypatch.setattr(upd, "exe_version", fake_version)
    return SimpleNamespace(folder=folder, exe=exe, data=folder / "data", said=said,
                           updater=lambda current="1.1.0": upd.Updater(folder / "data", current=current, exe=exe))


def test_the_exe_asset_is_read_from_the_release():
    info = upd._release_info(release_json(assets=[exe_asset()]))
    assert info["exe"] == {"id": 77, "size": len(NEW_EXE), "sha256": exe_asset()["digest"][7:]}
    for assets in (None, [], [exe_asset(name="MonitorApp.zip")], [exe_asset(state="starter")],
                   [exe_asset(id="77")], [exe_asset(size=0)], [exe_asset(size=10**10)], ["x"]):
        assert upd._release_info(release_json(assets=assets))["exe"] is None, assets
    assert upd._release_info(release_json(assets=[exe_asset(digest="md5:x")]))["exe"]["sha256"] is None


def test_the_exe_can_install_and_a_check_caches_its_file(exe_app):
    u = exe_app.updater()
    status = u.check()
    assert status["available"] and status["can_install"] and status["cannot_install_reason"] is None
    assert upd.read_json(exe_app.data / "update.json", {})["latest"]["exe"]["id"] == 77
    assert exe_app.updater().status()["available"]  # from the cache


def test_an_exe_update_swaps_the_exe_and_the_new_one_cleans_up(exe_app, gh):
    u = exe_app.updater()
    stopped = []
    u.stop_monitors = lambda: stopped.append(True)
    status = install_and_wait(u)
    assert status["install"]["state"] == "restarting" and stopped == [True]
    assert exe_app.said["ran"] == [NEW_EXE]  # the download was started before the swap
    assert exe_app.exe.read_bytes() == NEW_EXE
    assert (exe_app.folder / "MonitorApp.old.exe").read_bytes() == OLD_EXE
    assert sorted(p.name for p in exe_app.folder.iterdir()) == ["MonitorApp.exe", "MonitorApp.old.exe", "data"]
    pending = upd.read_json(exe_app.data / "updates" / "pending.json", {})
    assert {k: pending[k] for k in ("kind", "from", "to", "exe", "old", "state")} == {
        "kind": "exe", "from": "1.1.0", "to": "1.2.0", "exe": "MonitorApp.exe", "old": "MonitorApp.old.exe",
        "state": "installed"}
    assert [p.name for p in (exe_app.data / "updates").iterdir()] == ["pending.json"]  # the download is gone
    assert f"/repos/{REPO}/releases/assets/77" in gh.paths() and not any("zipball" in p for p in gh.paths())
    assert dict(gh.hits)[f"/repos/{REPO}/releases/assets/77"]["accept"] == "application/octet-stream"

    new = exe_app.updater(current="1.2.0")
    assert new.after_start() == {"ok": True, "from": "1.1.0", "to": "1.2.0", "message": "Updated to 1.2.0"}
    wait_for(lambda: not (exe_app.folder / "MonitorApp.old.exe").exists())
    assert sorted(p.name for p in exe_app.folder.iterdir()) == ["MonitorApp.exe", "data"]
    assert upd.read_json(exe_app.data / "updates" / "pending.json", {})["state"] == "done"


@pytest.mark.parametrize("problem, message", [
    ("checksum", "isn't the file GitHub lists for this release"),
    ("size", "The download was cut off"),
    ("not_windows", "The download isn't a Windows program"),
    ("other_version", "says it is '1.1.9', not 1.2.0"),
    ("does_not_start", "Antivirus may have blocked it"),
    ("no_exe", "This release has no MonitorApp.exe yet"),
])
def test_a_bad_exe_download_changes_nothing(exe_app, gh, problem, message):
    if problem == "checksum":
        gh.assets[77] = NEW_EXE[:-1] + b"!"
    elif problem == "size":
        gh.release = release_json(assets=[exe_asset(size=len(NEW_EXE) + 1, digest=None)])
    elif problem == "not_windows":
        gh.assets[77] = b"#!" + NEW_EXE[2:]
        gh.release = release_json(assets=[exe_asset(gh.assets[77])])
    elif problem == "other_version":
        exe_app.said["version"] = "1.1.9"
    elif problem == "does_not_start":
        exe_app.said["version"] = None
    elif problem == "no_exe":
        gh.release = release_json()
    u = exe_app.updater()
    stopped = []
    u.stop_monitors = lambda: stopped.append(True)
    status = install_and_wait(u)
    assert status["install"]["state"] == "failed" and message in status["install"]["error"]
    assert status["install"]["error"].endswith("Nothing was changed.")
    assert stopped == [] and exe_app.exe.read_bytes() == OLD_EXE
    assert sorted(p.name for p in exe_app.folder.iterdir()) == ["MonitorApp.exe", "data"]
    assert list((exe_app.data / "updates").glob("*")) == []


def test_an_exe_that_cannot_be_put_in_place_puts_the_old_one_back(exe_app, monkeypatch):
    real = upd._replace

    def replace(src, dst):
        if Path(src).name == ".MonitorApp.exe.new":
            raise PermissionError(13, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(upd, "_replace", replace)
    u = exe_app.updater()
    install_and_wait(u)
    result = u.status()["last_result"]
    assert result["ok"] is False and "Access is denied" in result["message"]
    assert result["message"].endswith("Nothing was changed.")
    assert exe_app.exe.read_bytes() == OLD_EXE
    assert sorted(p.name for p in exe_app.folder.iterdir()) == ["MonitorApp.exe", "data"]
    assert not (exe_app.data / "updates" / "pending.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="runs a shell script as the .exe")
def test_exe_version_runs_the_exe_with_version_check(tmp_path, monkeypatch):
    fake = tmp_path / "MonitorApp-1.2.0.exe"

    def script(body: str) -> Path:
        fake.write_text("#!/bin/sh\n" + body + "\n")
        fake.chmod(0o755)
        return fake

    assert upd.exe_version(script('[ "$1" = --version-check ] && printf 1.2.0 > "$2"')) == "1.2.0"
    with pytest.raises(upd.UpdateError, match="didn't start .exit code 3."):
        upd.exe_version(script("exit 3"))
    monkeypatch.setattr(upd, "EXE_CHECK_TIMEOUT_S", 0.5)
    with pytest.raises(upd.UpdateError, match="didn't answer in time"):
        upd.exe_version(script("sleep 5"))
    fake.unlink()
    with pytest.raises(upd.UpdateError, match="couldn't be started"):
        upd.exe_version(fake)


def frozen_main(monkeypatch, exe: Path, version: str = "1.2.0"):
    main_mod = load_main_py()
    monkeypatch.setattr(main_mod, "FROZEN", True)
    monkeypatch.setattr(main_mod, "APP_DIR", exe.parent)
    monkeypatch.setattr(main_mod, "_own_version", lambda: version)
    monkeypatch.setattr(sys, "executable", str(exe))
    started = []
    monkeypatch.setattr(main_mod.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    monkeypatch.delenv("MONITORAPP_LAUNCHER", raising=False)
    return main_mod, started


def test_a_new_exe_that_fails_to_start_swaps_the_old_one_back(exe_app, monkeypatch):
    u = exe_app.updater()
    install_and_wait(u)
    main_mod, started = frozen_main(monkeypatch, exe_app.exe)

    def broken():
        raise ImportError("No module named 'monitorapp.monitors.shopify'")

    monkeypatch.setattr(main_mod, "_load_app", broken)
    assert main_mod.main(["--data-dir", str(exe_app.data)]) == 0
    assert exe_app.exe.read_bytes() == OLD_EXE
    assert (exe_app.folder / "MonitorApp.failed.exe").read_bytes() == NEW_EXE
    assert not (exe_app.folder / "MonitorApp.old.exe").exists()
    assert len(started) == 1 and started[0][0] == [str(exe_app.exe), "--data-dir", str(exe_app.data),
                                                   "--after-update"]
    pending = upd.read_json(exe_app.data / "updates" / "pending.json", {})
    assert pending["state"] == "rolled_back" and pending["failed"] == "MonitorApp.failed.exe"
    assert "No module named" in pending["error"]

    old = exe_app.updater(current="1.1.0")  # the old .exe starts again
    assert old.after_start() == {"ok": False, "from": "1.1.0", "to": "1.2.0",
                                 "message": "Version 1.2.0 didn't start, so MonitorApp went back to 1.1.0."}
    wait_for(lambda: not (exe_app.folder / "MonitorApp.failed.exe").exists())
    assert sorted(p.name for p in exe_app.folder.iterdir()) == ["MonitorApp.exe", "data"]
    # It doesn't go back and forth: the next failure is just a failure.
    with pytest.raises(ImportError):
        main_mod.main(["--data-dir", str(exe_app.data)])
    assert len(started) == 1


def test_the_exe_guard_leaves_other_failures_alone(exe_app, monkeypatch):
    main_mod, started = frozen_main(monkeypatch, exe_app.exe)

    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "_load_app", broken)
    with pytest.raises(RuntimeError):  # no update at all
        main_mod.main(["--data-dir", str(exe_app.data)])
    install_and_wait(exe_app.updater())
    monkeypatch.setattr(sys, "executable", str(exe_app.folder / "MonitorApp.old.exe"))
    with pytest.raises(RuntimeError):  # the old .exe, started by hand
        main_mod.main(["--data-dir", str(exe_app.data)])
    monkeypatch.setattr(sys, "executable", str(exe_app.exe))
    monkeypatch.setattr(main_mod, "_own_version", lambda: "1.1.0")
    with pytest.raises(RuntimeError):  # not the version the update put there
        main_mod.main(["--data-dir", str(exe_app.data)])
    assert started == [] and exe_app.exe.read_bytes() == NEW_EXE


def test_a_new_exe_that_rejects_the_options_swaps_the_old_one_back(exe_app, monkeypatch):
    """What .github/scripts/exe_check.py does on Windows: a usage error is a failed start."""
    install_and_wait(exe_app.updater())
    main_mod, started = frozen_main(monkeypatch, exe_app.exe)
    monkeypatch.setattr(main_mod, "_load_app", lambda: app_mod.main)
    assert main_mod.main(["--data-dir", str(exe_app.data), "--port", "not-a-number"]) == 0
    assert exe_app.exe.read_bytes() == OLD_EXE
    assert (exe_app.folder / "MonitorApp.failed.exe").read_bytes() == NEW_EXE
    assert len(started) == 1
    assert upd.read_json(exe_app.data / "updates" / "pending.json", {})["state"] == "rolled_back"


def test_an_exe_update_cut_off_after_the_swap_counts_as_installed(exe_app, monkeypatch):
    install_and_wait(exe_app.updater())
    pending_file = exe_app.data / "updates" / "pending.json"
    upd.write_json(pending_file, {**upd.read_json(pending_file, {}), "state": "installing"})
    main_mod, _ = frozen_main(monkeypatch, exe_app.exe)
    monkeypatch.setattr(main_mod, "_load_app", lambda: lambda argv: 0)
    assert main_mod.main(["--data-dir", str(exe_app.data)]) == 0
    assert upd.read_json(pending_file, {})["state"] == "installed"
    assert exe_app.updater(current="1.2.0").after_start()["ok"] is True


def test_the_exe_keeps_its_data_folder_next_to_it_and_restarts_itself(tmp_path, monkeypatch):
    exe = tmp_path / "Apps" / "MonitorApp.exe"
    main_mod, _ = frozen_main(monkeypatch, exe)
    monkeypatch.delenv("MONITORAPP_DATA", raising=False)
    assert main_mod._data_dir([]) == exe.parent / "data"
    cmd, kwargs = main_mod.next_copy(["--after-update"])
    assert cmd == [str(exe), "--after-update"] and kwargs["cwd"] == str(exe.parent)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert app_mod.default_data_dir() == exe.parent / "data"
    cmd, kwargs = app_mod._next_copy(["--after-update"])
    assert cmd == [str(exe), "--after-update"] and kwargs["cwd"] == str(exe.parent)


def test_version_check_writes_the_version(tmp_path):
    out = tmp_path / "v.txt"
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "main.py"), "--version-check", str(out)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert out.read_text() == __version__
