"""Command-line jobs for the copy of MonitorApp that is already running, for a computer
with no screen (a server run with --no-window):

    python3 main.py --pair              # pair a phone: prints the code, its link and a QR code
    python3 main.py --install-update    # install the newest release, like "Update and restart"

They talk to the running copy's own dashboard on 127.0.0.1 (the port in the data
folder's instance.json), so they work only on that computer, where the dashboard is
trusted anyway. Nothing here starts the app.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME

HEADERS = {"X-MonitorApp": "1", "Content-Type": "application/json"}


class ControlError(Exception):
    """A message for the person at the terminal."""


class Running:
    """The running copy's dashboard API at 127.0.0.1:<port>."""

    def __init__(self, port: int, timeout: float = 10.0):
        self.port, self.timeout = port, timeout
        self.base = f"http://127.0.0.1:{port}"
        # No proxies: a system proxy (or HTTP_PROXY) would send even 127.0.0.1 elsewhere.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        headers = dict(HEADERS)
        if method != "GET":
            headers["Origin"] = self.base
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            try:
                message = json.load(exc).get("error") or exc.reason
            except (ValueError, AttributeError):
                message = exc.reason
            raise ControlError(str(message)) from None
        except (OSError, ValueError) as exc:
            raise ControlError(f"{APP_NAME} on port {self.port} didn't answer ({exc}).") from None

    def version(self) -> str | None:
        try:
            return self.call("GET", "/api/ping").get("version")
        except ControlError:
            return None


def find_running(data_dir: Path, recorded_port: Callable[[Path], int | None]) -> Running:
    port = recorded_port(data_dir)
    if port is None:
        raise ControlError(f"{APP_NAME} isn't running with the data folder {data_dir}. Start it first "
                           "(for example: sh run.sh --no-window, or systemctl --user start monitorapp).")
    running = Running(port)
    if running.version() is None:
        raise ControlError(f"{APP_NAME} isn't answering on port {port}. Is it running with the data folder {data_dir}?")
    return running


def qr_lines(text: str) -> list[str]:
    """``text`` as a QR code for a terminal, if the qrencode program is installed; else []."""
    exe = shutil.which("qrencode")
    if not exe:
        return []
    try:
        done = subprocess.run([exe, "-t", "UTF8", "-m", "2", text], capture_output=True, text=True,
                              encoding="utf-8", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return done.stdout.splitlines() if done.returncode == 0 else []


# ----------------------------------------------------------------------------- --pair
def pair(running: Running, out: Callable[[str], None] = print, wait: float = 5.0) -> int:
    remote = running.call("GET", "/api/remote")
    if not remote.get("enabled"):
        running.call("PUT", "/api/settings", {"remote_access": True})
        out("Phone access was off: it is on now.")
        deadline = time.monotonic() + wait
        remote = running.call("GET", "/api/remote")
        while not remote.get("listening") and not remote.get("error") and time.monotonic() < deadline:
            time.sleep(0.2)
            remote = running.call("GET", "/api/remote")
    if remote.get("error"):
        raise ControlError(f"Phone access can't start: {remote['error']}")
    started = running.call("POST", "/api/remote/pairing", {})
    code, urls, port = started["code"], started.get("urls") or [], remote.get("port")
    out("")
    out(f"  Pairing code: {code[:4]} {code[4:]}   (works once, for 10 minutes)")
    out("")
    if not urls:
        where = "Tailscale" if remote.get("tailscale_only") else "home network or Tailscale"
        out(f"  No {where} address found for this computer. On the phone, open")
        out(f"  http://<this computer's address>:{port}/pair?code={code}")
        return 0
    qr = qr_lines(urls[0])
    if qr:
        out("  Scan this with the phone's camera:")
        out("")
        for line in qr:
            out("  " + line)
        out("")
    out("  Or open this on the phone:" if qr else "  Open this on the phone, then tap Pair:")
    for url in urls:
        out(f"    {url}")
    if not qr:
        out("")
        out("  (Install qrencode to show a QR code here, e.g. sudo apt install qrencode.)")
    return 0


# ----------------------------------------------------------------------------- --install-update
def install_update(running: Running, version: str = "", out: Callable[[str], None] = print,
                   timeout: float = 600.0, poll: float = 1.0) -> int:
    # "v1.2.0" means 1.2.0: the server accepts both, and reports the version without the v.
    version = version.strip()
    if version[:1] in ("v", "V"):
        version = version[1:]
    status = running.call("POST", "/api/update/check", {})
    if status.get("check_error"):
        raise ControlError(f"Couldn't check for updates: {status['check_error']}")
    latest = (status.get("latest") or {}).get("version")
    current = status.get("current")
    if not version:
        if not status.get("available") or not latest:
            out(f"{APP_NAME} {current} is up to date.")
            return 0
        version = latest
    if not status.get("can_install"):
        raise ControlError(status.get("cannot_install_reason") or "Updates can't be installed here.")
    out(f"Installing {APP_NAME} {version} (now {current})...")
    running.call("POST", "/api/update/install", {"version": version})
    deadline = time.monotonic() + timeout
    seen_state = ""
    while time.monotonic() < deadline:
        time.sleep(poll)
        try:
            now = running.call("GET", "/api/update")
        except ControlError:  # restarting: the old copy has quit, the new one isn't up yet
            now = {"install": {"state": "restarting"}}
        install = now.get("install") or {}
        state = install.get("state") or ""
        if state == "failed":
            raise ControlError(f"The update failed: {install.get('error') or 'see the log'}")
        if state != seen_state and state in ("downloading", "verifying", "installing", "restarting"):
            out(f"  {state.capitalize()}...")
            seen_state = state
        if seen_state and state == "idle":  # busy before, idle now: the copy started after the update
            if now.get("current") == version:
                out(f"{APP_NAME} {version} is running.")
                return 0
            result = now.get("last_result") or {}
            raise ControlError(result.get("message") or f"{APP_NAME} {now.get('current')} is running, not {version}.")
    raise ControlError(f"{APP_NAME} {version} wasn't running after {int(timeout)} s. Check the log "
                       "(data/logs/monitorapp.log) and the Settings page.")
