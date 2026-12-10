"""Start MonitorApp: engine + local web server + an app window.

Window, in order of preference:
  1. pywebview, if installed (a real native window; closing it quits the app)
  2. Microsoft Edge / Google Chrome in "app mode" (a clean window without tabs
     or address bar; Edge ships with Windows so this works out of the box)
  3. the default web browser
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import APP_NAME, __version__
from .engine import Engine
from .events import EventBus
from .server import App, make_server
from .storage import Storage

log = logging.getLogger("monitorapp")

DEFAULT_PORT = 8686


def default_data_dir() -> Path:
    env = os.environ.get("MONITORAPP_DATA")
    if env:
        return Path(env).expanduser()
    if getattr(sys, "frozen", False):  # PyInstaller build: keep data next to the .exe
        return Path(sys.executable).resolve().parent / "data"
    return Path(__file__).resolve().parent.parent / "data"


def setup_logging(data_dir: Path, verbose: bool) -> None:
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(logs / "monitorapp.log", maxBytes=2_000_000, backupCount=3,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if verbose:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def _console(msg: str) -> None:
    """print() that never crashes on a Windows console that can't show a character."""
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)


def _existing_instance(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
            return json.loads(r.read().decode()).get("app") == APP_NAME
    except Exception:
        return False


def _find_chromium() -> str | None:
    candidates: list[str] = []
    if sys.platform == "win32":
        for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES"),
                     os.environ.get("LOCALAPPDATA")):
            if not base:
                continue
            candidates += [
                os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(base, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ]
    elif sys.platform == "darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    for name in ("msedge", "microsoft-edge", "google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "brave-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def open_app_window(url: str, data_dir: Path) -> None:
    exe = _find_chromium()
    if exe:
        profile = data_dir / "window-profile"
        args = [exe, f"--app={url}", "--window-size=1320,860", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"]
        try:
            kwargs = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | \
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
            return
        except OSError:
            pass
    webbrowser.open(url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="monitorapp", description="Store monitors with a dashboard.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MONITORAPP_PORT", DEFAULT_PORT)))
    parser.add_argument("--data-dir", type=Path, default=None, help="where settings, tasks and state live")
    parser.add_argument("--no-window", action="store_true", help="don't open a window (server only)")
    parser.add_argument("--browser", action="store_true", help="use a browser window even if pywebview is installed")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    data_dir = (args.data_dir or default_data_dir()).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(data_dir, args.verbose)

    if _existing_instance(args.port):
        url = f"http://127.0.0.1:{args.port}/"
        _console(f"{APP_NAME} is already running at {url}: opening it.")
        if not args.no_window:
            open_app_window(url, data_dir)
        return 0

    storage = Storage(data_dir)
    bus = EventBus()
    engine = Engine(storage, bus)
    stop_event = threading.Event()
    app = App(engine, on_shutdown=stop_event.set)
    server = make_server(app, port=args.port)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="http", daemon=True).start()
    engine.start()

    _console(f"\n  {APP_NAME} {__version__} is running at {url}")
    _console(f"  Data folder: {data_dir}")
    _console("  Keep this window open while monitoring. Press Ctrl+C to quit.\n")

    def _graceful(*_: object) -> None:
        stop_event.set()

    try:
        signal.signal(signal.SIGINT, _graceful)
        signal.signal(signal.SIGTERM, _graceful)
    except (ValueError, AttributeError):
        pass

    used_webview = False
    if not args.no_window and not args.browser:
        try:
            import webview  # type: ignore

            used_webview = True
            webview.create_window(APP_NAME, url, width=1320, height=860, min_size=(980, 640),
                                  background_color="#0b0d12")
            webview.start()  # blocks until the window is closed
            stop_event.set()
        except Exception as exc:  # not installed, or no GUI backend on this machine
            if used_webview:
                log.warning("pywebview failed (%s); using a browser window instead", exc)
            used_webview = False
    if not args.no_window and not used_webview:
        open_app_window(url, data_dir)

    try:
        while not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    _console("  Stopping monitors...")
    server.closing = True
    engine.shutdown()
    server.shutdown()
    server.server_close()
    _console("  Bye!")
    return 0
