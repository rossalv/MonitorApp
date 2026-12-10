"""Start MonitorApp: engine + local web server (+ phone access if it is on) + an app window.

Window, in order of preference:
  1. pywebview, if installed (a real native window; closing it quits the app)
  2. Microsoft Edge / Google Chrome in "app mode" (a clean window without tabs
     or address bar; Edge ships with Windows so this works out of the box)
  3. the default web browser

One copy runs per data folder: a second launch finds the running one (its port is in
``data/instance.json``) and just opens its window.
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
from .util import write_json

log = logging.getLogger("monitorapp")
_console_handler = None  # the Windows console handler must outlive every call into it

DEFAULT_PORT = 8686
INSTANCE_FILE = "instance.json"  # {"port", "pid"} of the copy running on this data folder


def default_data_dir() -> Path:
    env = os.environ.get("MONITORAPP_DATA")
    if env:
        return Path(env).expanduser()
    if getattr(sys, "frozen", False):  # PyInstaller build: keep data next to the .exe
        return Path(sys.executable).resolve().parent / "data"
    return Path(__file__).resolve().parent.parent / "data"


def setup_logging(data_dir: Path, verbose: bool) -> list[logging.Handler]:
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(logs / "monitorapp.log", maxBytes=2_000_000, backupCount=3,
                                              encoding="utf-8", errors="backslashreplace")
    handlers: list[logging.Handler] = [fh]
    if verbose:
        handlers.append(logging.StreamHandler())
    for h in handlers:
        h.setFormatter(fmt)
        root.addHandler(h)
    return handlers


def _console(msg: str) -> None:
    """print() that never crashes on a Windows console that can't show a character
    (or that is being closed)."""
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
    except (OSError, ValueError):
        pass


def _existing_instance(port: int) -> bool:
    # No proxies: a system proxy (or HTTP_PROXY) would send even 127.0.0.1 elsewhere.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
            return json.loads(r.read().decode()).get("app") == APP_NAME
    except Exception:
        return False


def _lock_data_dir(data_dir: Path):
    """Take a lock on the data folder for the life of the process, so two copies never
    run the same tasks (every alert twice) or overwrite each other's files. Returns
    the open lock file (keep it), or None if another copy holds it. The OS releases
    the lock when the process ends, even after a crash."""
    fh = open(data_dir / "instance.lock", "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _recorded_port(data_dir: Path) -> int | None:
    try:
        port = json.loads((data_dir / INSTANCE_FILE).read_text("utf-8-sig")).get("port")
    except (OSError, ValueError, AttributeError):
        return None
    return port if isinstance(port, int) else None


def _open_running_copy(data_dir: Path, args: argparse.Namespace) -> int:
    """Another copy holds this data folder: open its window instead of starting a
    second one. It may still be starting up, so give it a few seconds."""
    deadline = time.monotonic() + 10
    while True:
        port = _recorded_port(data_dir) or args.port
        if _existing_instance(port):
            url = f"http://127.0.0.1:{port}/"
            _console(f"{APP_NAME} is already running at {url}: opening it.")
            if not args.no_window:
                open_app_window(url, data_dir)
            return 0
        if time.monotonic() > deadline:
            _console(f"{APP_NAME} is already running with this data folder ({data_dir}), but it doesn't answer.\n"
                     "Close the other MonitorApp window or console, then start it again.")
            return 1
        time.sleep(0.5)


def _on_console_close(callback) -> object | None:
    """Windows: closing the console window, logging off or shutting down ends the
    process without any signal Python waits for, so nothing would be saved. Run
    ``callback`` instead; Windows kills the process ~5 s later or when it returns.
    Returns the handler (keep a reference), or None elsewhere."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    def handler(event: int) -> bool:
        if event in (2, 5, 6):  # CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT
            callback()
            return True
        return False  # Ctrl+C / Ctrl+Break: Python's own handling (SIGINT / SIGBREAK)

    fn = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(handler)
    return fn if ctypes.windll.kernel32.SetConsoleCtrlHandler(fn, True) else None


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
    lock = _lock_data_dir(data_dir)
    if lock is None:
        return _open_running_copy(data_dir, args)
    handlers = setup_logging(data_dir, args.verbose)  # only now: one process per log file
    try:
        return _run(args, data_dir)
    finally:
        for h in handlers:
            logging.getLogger().removeHandler(h)
            h.close()
        lock.close()


def _run(args: argparse.Namespace, data_dir: Path) -> int:
    storage = Storage(data_dir)
    bus = EventBus()
    try:
        engine = Engine(storage, bus)
    except OSError as exc:  # a data file stayed locked by another program
        name = Path(exc.filename).name if exc.filename else "a data file"
        _console(f"\n  Could not read {name}: {exc.strerror or exc}\n"
                 "  Close programs that may be using the MonitorApp data folder (OneDrive, antivirus,\n"
                 f"  backup tools), then start MonitorApp again. Data folder: {data_dir}\n")
        return 1
    stop_event = threading.Event()
    app = App(engine, on_shutdown=stop_event.set)
    server = make_server(app, port=args.port)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    instance_file = data_dir / INSTANCE_FILE
    write_json(instance_file, {"port": port, "pid": os.getpid()})
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="http", daemon=True).start()
    engine.start()
    app.remote.apply()  # phone access: listens on the network only while it is turned on

    _console(f"\n  {APP_NAME} {__version__} is running at {url}")
    remote = app.remote.status()
    if remote["listening"]:
        urls = ", ".join(a["url"] for a in remote["addresses"])
        _console(f"  Phone access: {urls}" if urls else f"  Phone access is on (port {remote['port']})")
    elif remote["error"]:
        _console(f"  Phone access could not start: {remote['error']}")
    _console(f"  Data folder: {data_dir}")
    _console("  Keep this window open while monitoring. Press Ctrl+C to quit.\n")

    def _graceful(*_: object) -> None:
        stop_event.set()

    try:
        signal.signal(signal.SIGINT, _graceful)
        signal.signal(signal.SIGTERM, _graceful)
        if hasattr(signal, "SIGBREAK"):  # Ctrl+Break on Windows
            signal.signal(signal.SIGBREAK, _graceful)
    except (ValueError, AttributeError):
        pass

    console_closing = threading.Event()
    saved = threading.Event()
    used_webview = False

    def _console_closed() -> None:  # runs on a Windows thread; must return within ~5 s
        console_closing.set()
        stop_event.set()
        if used_webview:  # the main thread is inside webview.start(): close its window
            try:
                import webview  # type: ignore
                for window in list(webview.windows):
                    window.destroy()
            except Exception:
                pass
        saved.wait(4.5)

    global _console_handler
    _console_handler = _on_console_close(_console_closed)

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
    app.remote.close()  # phones can't change anything while we quit
    if engine.notifier.pending():
        _console(f"  Sending {engine.notifier.pending()} queued Discord alert(s)...")
    if console_closing.is_set():  # Windows gives us about 5 s in all
        engine.shutdown(timeout=1.5, discord_timeout=1.5)
    else:
        engine.shutdown()
    try:
        instance_file.unlink()
    except OSError:
        pass
    saved.set()
    server.shutdown()
    server.server_close()
    _console("  Bye!")
    return 0
