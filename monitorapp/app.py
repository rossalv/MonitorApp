"""Start MonitorApp: engine + local web server (+ phone access if it is on) + an app window.

Window, in order of preference:
  1. pywebview, if installed (a real native window; closing it quits the app)
  2. Microsoft Edge / Google Chrome in "app mode" (a clean window without tabs
     or address bar; Edge ships with Windows so this works out of the box)
  3. the default web browser

One copy runs per data folder: a second launch finds the running one (its port is in
``data/instance.json``) and just opens its window.

After an in-app update (updater.py) the app restarts itself: it exits with
RESTART_EXIT_CODE, which run.sh, and run.bat when it keeps its console
(MONITORAPP_LAUNCHER=1), answer by starting it again; started any other way it starts the
new copy itself, with --after-update so that copy waits for this one to let go of the
data folder.

On Windows run.bat starts the app with pythonw.exe, so there is no console window:
main.py sends what _console() prints to data/logs/console.log, and the app is quit from
Settings.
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
from .updater import (APP_ROOT, RESTART_EXIT_CODE, clear_restart_info, read_restart_info, save_restart_info)
from .util import write_json

log = logging.getLogger("monitorapp")
_console_handler = None  # the Windows console handler must outlive every call into it

DEFAULT_PORT = 8686
INSTANCE_FILE = "instance.json"  # {"port", "pid"} of the copy running on this data folder
# The page background in each theme: --bg in web/css/base.css (theme.js and theme-boot.js
# have the same two). The window's title bar gets this colour.
WINDOW_COLORS = {"dark": "#0b0d12", "light": "#f6f7f9"}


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
                open_app_window(url, data_dir, _running_copy_theme(port))
            return 0
        if time.monotonic() > deadline:
            _console(f"{APP_NAME} is already running with this data folder ({data_dir}), but it doesn't answer.\n"
                     "Close the other MonitorApp window or console (or end its pythonw.exe in Task Manager),\n"
                     "then start it again.")
            return 1
        time.sleep(0.5)


def _running_copy_theme(port: int) -> str | None:
    """The theme chosen in the copy that is already running (its window is opened from here)."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/settings", headers={"X-MonitorApp": "1"})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            theme = json.load(resp).get("theme")
    except (OSError, ValueError, AttributeError):
        return None
    return theme if isinstance(theme, str) else None


def _lock_after_update(data_dir: Path, wait: float = 20.0):
    """--after-update: the copy that is restarting may still be saving and quitting,
    so wait for it to let go of the data folder (instead of handing over to it)."""
    deadline = time.monotonic() + wait
    lock = _lock_data_dir(data_dir)
    while lock is None and time.monotonic() < deadline:
        time.sleep(0.25)
        lock = _lock_data_dir(data_dir)
    return lock


def _restart_args(argv: list[str], data_dir: Path) -> list[str]:
    """The same arguments for the next copy, with the data folder as an absolute path
    (the copy starts in the app folder, where a relative one would mean another folder)
    and --after-update. main.py has the same for its crash guard."""
    out: list[str] = []
    skip = False
    for arg in argv:
        name = arg.split("=", 1)[0]
        if skip:
            skip = False
        elif len(name) >= 3 and "--data-dir".startswith(name):  # argparse takes --data for --data-dir too
            skip = "=" not in arg
        elif arg != "--after-update":
            out.append(arg)
    return [*out, "--data-dir", str(data_dir), "--after-update"]


def _frozen() -> bool:
    """Running as MonitorApp.exe (a PyInstaller build, see packaging/)."""
    return bool(getattr(sys, "frozen", False))


def _no_console() -> bool:
    """Started by run.bat with pythonw.exe (Python without a console window), or the
    .exe, which is built without one."""
    return sys.platform == "win32" and (_frozen() or Path(sys.executable).name.lower() == "pythonw.exe")


def _cmd_quote(arg: str) -> str:
    """One argument for a cmd.exe command line: quoted as Python reads it back, and also
    when it holds a character that means something to cmd.exe outside quotes."""
    quoted = subprocess.list2cmdline([arg])
    if quoted == arg and any(c in arg for c in "&|<>^()"):
        quoted = '"' + arg + "\\" * (len(arg) - len(arg.rstrip("\\"))) + '"'
    return quoted


def _next_copy(args: list[str]) -> tuple[list[str] | str, dict]:
    """The command that starts the next copy, and what Popen needs for it besides.
    Without a console (run.bat has ended) it is run.bat again, which first installs a
    changed requirements.txt: by its name alone, from the app folder (cmd.exe drops the
    quotes around a path that starts its command), in a minimised window, which closes
    by itself unless run.bat has a problem to show. main.py has the same for its crash
    guard."""
    kwargs: dict = {"cwd": str(APP_ROOT), "stdin": subprocess.DEVNULL}
    if _frozen():  # the .exe itself, from its own folder; it has no console to give a window to
        kwargs["cwd"] = str(Path(sys.executable).resolve().parent)
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        return [sys.executable, *args], kwargs
    if _no_console() and (APP_ROOT / "run.bat").is_file():
        show = subprocess.STARTUPINFO()
        show.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        show.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        kwargs["startupinfo"] = show
        cmd = " ".join(map(_cmd_quote, [os.environ.get("COMSPEC") or "cmd.exe", "/c", "run.bat", *args]))
    else:
        cmd = [sys.executable, str(APP_ROOT / "main.py"), *args]
    if sys.platform == "win32":  # python.exe: its own console window, like the one it replaces
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | \
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return cmd, kwargs


def _start_again(argv: list[str], data_dir: Path) -> int:
    """Restart without a launcher (py main.py, or run.bat without its console): start a
    new copy, detached from this one, which waits for this one to quit."""
    cmd, kwargs = _next_copy(_restart_args(argv, data_dir))
    try:
        subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        _console(f"  Could not start {APP_NAME} again ({exc}). Start it again yourself to finish the update.")
        return 1
    _console(f"  Starting {APP_NAME} again...")
    return 0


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


def _system_theme() -> str | None:
    """How the operating system shows apps, "dark" or "light"; None when it can't be told."""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
                return "light" if winreg.QueryValueEx(key, "AppsUseLightTheme")[0] else "dark"
        if sys.platform == "darwin":  # the key only exists in dark mode
            done = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                  capture_output=True, text=True, timeout=3)
            return "dark" if done.stdout.strip().lower() == "dark" else "light"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def window_theme(theme: str | None) -> str | None:
    """The theme setting (light | dark | system) as the window should look: "dark",
    "light", or None when it follows a system whose theme can't be told."""
    return theme if theme in WINDOW_COLORS else _system_theme()


def _window_theme_args(theme: str | None) -> list[str]:
    """Edge/Chrome draw the app window's title bar in the browser's own colours (light
    grey unless Windows itself is dark), not the page's: `theme-color` only counts for
    an installed web app. So give the window's own browser profile a theme in the page's
    background colour. It applies when the window opens; after switching theme in the
    app, the title bar follows the next time the window is opened."""
    resolved = window_theme(theme)
    if resolved is None:
        return []
    red, green, blue = bytes.fromhex(WINDOW_COLORS[resolved][1:])
    args = [f"--install-autogenerated-theme={red},{green},{blue}"]
    if theme == "dark":  # a browser without that switch still gets its own dark title bar
        args.append("--force-dark-mode")
    return args


def open_app_window(url: str, data_dir: Path, theme: str | None = None) -> None:
    exe = _find_chromium()
    if exe:
        profile = data_dir / "window-profile"
        args = [exe, f"--app={url}", "--window-size=1320,860", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-features=Translate",
                *_window_theme_args(theme)]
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
    parser.add_argument("--after-update", action="store_true", help=argparse.SUPPRESS)  # see _start_again
    parser.add_argument("-v", "--verbose", action="store_true")
    jobs = parser.add_mutually_exclusive_group()  # for the copy already running (control.py)
    jobs.add_argument("--pair", action="store_true",
                      help="pair a phone with the running copy: prints a code, its link and a QR code")
    jobs.add_argument("--install-update", nargs="?", const="", default=None, metavar="VERSION",
                      help="install the newest release (or VERSION) into the running copy, then restart it")
    argv = list(sys.argv[1:] if argv is None else argv)
    # A usage error still counts as a failed start (main.py rolls an update back): a new
    # version may reject options the old one was started with.
    args = parser.parse_args(argv)

    data_dir = (args.data_dir or default_data_dir()).resolve()
    if args.pair or args.install_update is not None:
        try:
            return _control(args, data_dir)
        except BaseException as exc:
            raise _not_a_start(exc)
    data_dir.mkdir(parents=True, exist_ok=True)
    lock = _lock_after_update(data_dir) if args.after_update else _lock_data_dir(data_dir)
    if lock is None:
        return _open_running_copy(data_dir, args)
    handlers = setup_logging(data_dir, args.verbose)  # only now: one process per log file
    try:
        rc = _run(args, data_dir)
    finally:
        for h in handlers:
            logging.getLogger().removeHandler(h)
            h.close()
        lock.close()
    if rc == RESTART_EXIT_CODE and os.environ.get("MONITORAPP_LAUNCHER") != "1":
        return _start_again(argv, data_dir)
    return rc


def _not_a_start(exc: BaseException) -> BaseException:
    """Mark an error as one that isn't this version failing to start (a job for the
    running copy: --pair / --install-update): main.py's crash guard then doesn't roll an
    update back. main.py reads the mark from the exception itself, without importing monitorapp."""
    setattr(exc, "monitorapp_not_a_start", True)
    return exc


def _control(args: argparse.Namespace, data_dir: Path) -> int:
    """--pair / --install-update: a job for the copy already running on ``data_dir``."""
    from . import control

    try:
        running = control.find_running(data_dir, _recorded_port)
        if args.pair:
            return control.pair(running, out=_console)
        return control.install_update(running, args.install_update, out=_console)
    except control.ControlError as exc:
        _console(str(exc))
        return 1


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
    restart = threading.Event()  # an update was installed (or failed): quit, then start again
    app = App(engine, on_shutdown=stop_event.set)
    updater = app.updater
    # Restarted by an update: the browser window of the copy before is still open, on its port.
    restarted = read_restart_info(data_dir)
    server = make_server(app, port=(restarted or {}).get("port") or args.port)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    instance_file = data_dir / INSTANCE_FILE
    write_json(instance_file, {"port": port, "pid": os.getpid()})
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="http", daemon=True).start()
    update_result = updater.after_start()  # the server is up: an update that just happened worked
    engine.start()
    app.remote.apply()  # phone access: listens on the network only while it is turned on
    updater.start()  # checks for updates soon, then once a day (unless turned off)

    _console(f"\n  {APP_NAME} {__version__} is running at {url}")
    if update_result:
        _console(f"  {update_result['message']}")
    remote = app.remote.status()
    if remote["listening"]:
        urls = ", ".join(a["url"] for a in remote["addresses"])
        _console(f"  Phone access: {urls}" if urls else f"  Phone access is on (port {remote['port']})")
    elif remote["error"]:
        _console(f"  Phone access could not start: {remote['error']}")
    _console(f"  Data folder: {data_dir}")
    if _no_console():
        _console("  Running without a console window. To quit: Settings, then Quit MonitorApp.\n")
    else:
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
    window = "none"  # how the window was shown: none | webview | browser (stays open across a restart)
    stop_lock = threading.Lock()
    monitors_stopped = False

    def _close_webview() -> None:
        if used_webview:  # the main thread is inside webview.start(): close its window
            try:
                import webview  # type: ignore
                for w in list(webview.windows):
                    w.destroy()
            except Exception:
                pass

    def _console_closed() -> None:  # runs on a Windows thread; must return within ~5 s
        console_closing.set()
        stop_event.set()
        _close_webview()
        saved.wait(4.5)

    def _stop_monitors() -> None:
        """Quit and the updater share this: phones off, tasks stopped, state saved,
        queued Discord alerts sent (or kept for the next start). Runs once."""
        nonlocal monitors_stopped
        with stop_lock:
            if monitors_stopped:
                return
            monitors_stopped = True
            _console("  Stopping monitors...")
            app.remote.close()  # phones can't change anything while we quit
            if engine.notifier.pending():
                _console(f"  Sending {engine.notifier.pending()} queued Discord alert(s)...")
            if console_closing.is_set():  # Windows gives us about 5 s in all
                engine.shutdown(timeout=1.5, discord_timeout=1.5)
            else:
                engine.shutdown()

    def _restart() -> None:
        if stop_event.is_set():  # Quit came first: the new version starts next time
            return
        restart.set()
        stop_event.set()
        _close_webview()

    updater.stop_monitors = _stop_monitors
    updater.on_restart = _restart

    global _console_handler
    _console_handler = _on_console_close(_console_closed)

    theme = engine.get_settings().get("theme")
    if restarted and restarted.get("window") == "browser" and restarted.get("port") == port:
        window = "browser"  # the window from before the restart reconnects by itself
        _console("  The app window reconnects by itself.")
    elif not args.no_window and not args.browser:
        try:
            import webview  # type: ignore

            used_webview = True
            window = "webview"
            clear_restart_info(data_dir)
            webview.create_window(APP_NAME, url, width=1320, height=860, min_size=(980, 640),
                                  background_color=WINDOW_COLORS[window_theme(theme) or "dark"])
            webview.start()  # blocks until the window is closed
            stop_event.set()
        except Exception as exc:  # not installed, or no GUI backend on this machine
            if used_webview:
                log.warning("pywebview failed (%s); using a browser window instead", exc)
            used_webview = False
            window = "none"
    if not args.no_window and window == "none":
        window = "browser"
        open_app_window(url, data_dir, theme)
    clear_restart_info(data_dir)  # only now: if this version fails before, the one put back still needs it

    try:
        while not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    updater.close()  # an update that is changing files finishes first
    server.closing = True
    _stop_monitors()
    try:
        instance_file.unlink()
    except OSError:
        pass
    saved.set()
    server.shutdown()
    server.server_close()
    if restart.is_set():
        save_restart_info(data_dir, window, port)
        _console(f"  Restarting {APP_NAME}...")
        return RESTART_EXIT_CODE
    _console("  Bye!")
    return 0
