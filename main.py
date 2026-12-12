"""Run MonitorApp:  py main.py   (or double-click run.bat on Windows).

run.bat starts this file with pythonw.exe, which has no console window: what would be
printed goes to data/logs/console.log instead, and a start that fails shows a message box
(see _main_without_console).

This file is also the safety net for in-app updates (monitorapp/updater.py). The
updater copies every file it replaces to data/updates/backup-<old version>/ and notes
the update in data/updates/pending.json. If the new version then fails before its
server is up, the old files are put back and the old version starts again, once. If
an update was cut off halfway (power cut), the old files are put back before anything
starts. pending.json says "restoring" while files are being put back, so a restore that
fails partway (a file held open) is tried again at every start until it is complete.
This code is here, with the standard library only, because the new monitorapp package
is the thing that failed: nothing below imports it before deciding.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# run.bat / run.sh start MonitorApp again on this exit code (not 3: that is abort() on
# Windows). Same as monitorapp/updater.py; never change it.
RESTART_EXIT_CODE = 75
_BACKUP_NAME = re.compile(r"backup-[0-9A-Za-z._-]{1,40}")
_VERSION = re.compile(r"v?([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})")
_INIT_FILE = "monitorapp/__init__.py"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    data_dir = _data_dir(argv)
    try:
        _undo_unfinished_update(data_dir, wait=20.0 if "--after-update" in argv else 0.0)
        return _load_app()(argv)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # SystemExit too: a new version that rejects the old arguments
        if isinstance(exc, SystemExit) and exc.code in (None, 0, RESTART_EXIT_CODE):
            raise
        undone = _undo_failed_update(data_dir)
        if undone is None:
            raise
        if not undone:
            return 1  # the error and what happened are on the console already
    return _start_again(argv, data_dir)


def _load_app():
    from monitorapp.app import main as app_main
    return app_main


# ------------------------------------------------------------------------- the guard
def _undo_unfinished_update(data_dir: Path, wait: float = 0.0) -> None:
    """Put the old files back if an update stopped while it replaced them ("installing":
    a power cut) or while they were being put back ("restoring": a file was held open).
    ``wait``: how long the copy before may still need to let go of the data folder."""
    pending = _read_pending(data_dir)
    if not pending or pending.get("state") not in ("installing", "restoring"):
        return
    lock = _lock(data_dir, wait)
    if lock is None:  # the copy that is installing it is still running
        return
    try:
        pending = _read_pending(data_dir)
        if not pending or pending.get("state") not in ("installing", "restoring"):
            return
        old, new = pending.get("from"), pending.get("to")
        message = pending.get("message") if pending.get("state") == "restoring" else None
        if not isinstance(message, str):
            message = f"The update to {new} was interrupted, so MonitorApp went back to {old}."
        _console(f"\n  The update to {new} didn't finish. Putting {old} back...")
        _put_old_version_back(data_dir, pending, message, str(pending.get("error") or ""))
    finally:
        lock.close()


def _undo_failed_update(data_dir: Path) -> bool | None:
    """The app failed to start. If it is the version an update just installed (its
    server never came up, or the update would be marked done), put the old files back
    and record why for the UI. Returns True if the old version should start again,
    False if putting it back failed (the next start tries again), None if this wasn't
    right after an update."""
    pending = _read_pending(data_dir)
    if not pending or pending.get("state") != "installed" or _parse(disk_version()) is None \
            or _parse(disk_version()) != _parse(pending.get("to")):
        return None  # not right after an update (or already rolled back once: never loop)
    error = "".join(traceback.format_exception_only(*sys.exc_info()[:2])).strip()[:300]
    old, new = pending.get("from"), pending.get("to")
    lock = _lock(data_dir, 5.0)
    if lock is None:
        return None
    try:
        traceback.print_exc()
        _console(f"\n  MonitorApp {new} didn't start. Putting {old} back...")
        return _put_old_version_back(data_dir, pending,
                                     f"Version {new} didn't start, so MonitorApp went back to {old}.", error)
    finally:
        lock.close()


def _put_old_version_back(data_dir: Path, pending: dict, message: str, error: str = "") -> bool:
    """Mark the update "restoring", restore the backup, then mark it "rolled_back" (the
    old version shows ``message`` once it is up). If the restore fails it stays
    "restoring", and the next start tries again."""
    pending = {**pending, "message": message, "error": error}
    _write_pending(data_dir, {**pending, "state": "restoring"})
    try:
        restore(data_dir, pending)
    except Exception as exc:
        _console(f"  That didn't work ({exc}).\n  MonitorApp tries again the next time it starts. If this keeps "
                 "happening, download MonitorApp again from https://github.com/rossalv/MonitorApp/releases "
                 "(keep your data folder).")
        return False
    _write_pending(data_dir, {**pending, "state": "rolled_back"})
    _console(f"  {message}")
    return True


def restore(data_dir: Path, pending: dict, root: Path = ROOT) -> None:
    """Put the app folder back as it was before the update in ``pending``: the files it
    replaced or deleted come back from the backup, the files it added go."""
    name = pending.get("backup")
    if not (isinstance(name, str) and _BACKUP_NAME.fullmatch(name)):
        raise ValueError("the update left no backup")
    backup = data_dir / "updates" / name
    manifest = json.loads((backup / "backup.json").read_text("utf-8"))
    # Every path is checked before anything changes.
    put_back = [_safe(rel) for rel in list(manifest["replaced"]) + list(manifest["deleted"])]
    added = [_safe(rel) for rel in manifest["added"]]
    dirs = [_safe(rel) for rel in manifest.get("dirs_added", [])]
    # The added files go first (on Windows a file renamed only in case has one name for
    # both), the version file last: until it is back, a restore that stopped partway
    # still looks unfinished.
    for rel in added:
        try:
            os.remove(root / rel)
        except FileNotFoundError:
            pass
    put_back = [r for r in put_back if r != _INIT_FILE] + [r for r in put_back if r == _INIT_FILE]
    for rel in put_back:
        _put_back(backup / "files" / rel, root / rel)
    for rel in sorted(dirs, key=lambda d: d.count("/"), reverse=True):
        try:
            os.rmdir(root / rel)
        except OSError:
            pass


def disk_version(root: Path = ROOT) -> str | None:
    """The __version__ in monitorapp/__init__.py, read with ast (never imported): the
    one top-level ``__version__ = "..."``, or None."""
    try:
        tree = ast.parse((root / "monitorapp" / "__init__.py").read_bytes())
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    found = [node.value.value for node in tree.body
             if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id == "__version__" and isinstance(node.value, ast.Constant)
             and isinstance(node.value.value, str)]
    return found[0] if len(found) == 1 else None


def _parse(version: object) -> tuple[int, ...] | None:
    m = _VERSION.fullmatch(version) if isinstance(version, str) else None
    return tuple(int(n) for n in m.groups()) if m else None


def _safe(rel: object) -> str:
    """A path from the backup's list: relative, inside the app folder, nothing odd."""
    if not (isinstance(rel, str) and rel and "\\" not in rel and ":" not in rel and not rel.startswith("/")
            and all(part not in ("", ".", "..") for part in rel.split("/"))):
        raise ValueError(f"bad path in the backup list: {rel!r}")
    first = rel.split("/")[0].casefold()
    if first in ("data", ".venv", "venv", ".git"):
        raise ValueError(f"bad path in the backup list: {rel!r}")
    return rel


def _put_back(src: Path, dst: Path) -> None:
    try:
        if dst.is_file() and src.read_bytes() == dst.read_bytes():
            return  # unchanged (run.bat may be running: leave it alone)
    except OSError:
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.restore-{os.getpid()}.tmp")
    try:
        shutil.copy2(src, tmp)
        for attempt in range(6):  # Windows: antivirus can hold a file for a moment
            try:
                os.replace(tmp, dst)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.1 * (attempt + 1))
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _write_pending(data_dir: Path, pending: dict) -> None:
    path = data_dir / "updates" / "pending.json"
    tmp = path.with_name(f".pending.json.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(pending, indent=2), "utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        _console(f"  Could not note what happened ({exc}).")


def _read_pending(data_dir: Path) -> dict | None:
    try:
        data = json.loads((data_dir / "updates" / "pending.json").read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_data_dir_option(arg: str) -> bool:
    """--data-dir, or a shortening argparse accepts for it (--data, --d)."""
    name = arg.split("=", 1)[0]
    return len(name) >= 3 and "--data-dir".startswith(name)


def _data_dir(argv: list[str]) -> Path:
    """The data folder app.py will use (--data-dir, MONITORAPP_DATA or ./data)."""
    found = None
    for i, arg in enumerate(argv):
        if not _is_data_dir_option(arg):
            continue
        if "=" in arg:
            found = Path(arg.split("=", 1)[1])
        elif i + 1 < len(argv):
            found = Path(argv[i + 1])
    if found is None:
        env = os.environ.get("MONITORAPP_DATA")
        found = Path(env).expanduser() if env else ROOT / "data"
    try:
        return found.resolve()
    except OSError:
        return found


def _lock(data_dir: Path, wait: float = 0.0):
    """The data folder's lock, as app.py takes it (None if another copy runs and
    doesn't let go within ``wait`` seconds)."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fh = open(data_dir / "instance.lock", "a+b")
        except OSError:
            return None
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            fh.close()
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def restart_args(argv: list[str], data_dir: Path) -> list[str]:
    """The arguments for the next copy: the same, with the data folder as an absolute
    path (it starts in the app folder, where a relative one would mean another folder)
    and --after-update. app.py has the same."""
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
        elif _is_data_dir_option(arg):
            skip = "=" not in arg
        elif arg != "--after-update":
            out.append(arg)
    return [*out, "--data-dir", str(data_dir), "--after-update"]


def no_console() -> bool:
    """Started by run.bat with pythonw.exe: Python without a console window."""
    return sys.platform == "win32" and Path(sys.executable).name.lower() == "pythonw.exe"


def _cmd_quote(arg: str) -> str:
    """One argument for a cmd.exe command line: quoted as Python reads it back, and also
    when it holds a character that means something to cmd.exe outside quotes."""
    quoted = subprocess.list2cmdline([arg])
    if quoted == arg and any(c in arg for c in "&|<>^()"):
        quoted = '"' + arg + "\\" * (len(arg) - len(arg.rstrip("\\"))) + '"'
    return quoted


def next_copy(args: list[str], root: Path = ROOT) -> tuple[list[str] | str, dict]:
    """The command that starts the next copy, and what Popen needs for it besides.
    Without a console (run.bat has ended) it is run.bat again, which first installs a
    changed requirements.txt: by its name alone, from the app folder (cmd.exe drops the
    quotes around a path that starts its command), in a minimised window, which closes
    by itself unless run.bat has a problem to show. app.py has the same."""
    kwargs: dict = {"cwd": str(root), "stdin": subprocess.DEVNULL}
    if no_console() and (root / "run.bat").is_file():
        show = subprocess.STARTUPINFO()
        show.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        show.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        kwargs["startupinfo"] = show
        cmd = " ".join(map(_cmd_quote, [os.environ.get("COMSPEC") or "cmd.exe", "/c", "run.bat", *args]))
    else:
        cmd = [sys.executable, str(root / "main.py"), *args]
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | \
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return cmd, kwargs


def _start_again(argv: list[str], data_dir: Path) -> int:
    """Start the version that was put back: run.bat / run.sh do it on RESTART_EXIT_CODE;
    otherwise start it from here, once (it won't roll back again)."""
    if os.environ.get("MONITORAPP_LAUNCHER") == "1":
        return RESTART_EXIT_CODE
    cmd, kwargs = next_copy(restart_args(argv, data_dir))
    try:
        subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        _console(f"  Could not start MonitorApp again ({exc}). Start it again yourself.")
        return 1
    return 0


def _console(msg: str) -> None:
    try:
        print(msg, flush=True)
    except (OSError, ValueError, UnicodeEncodeError):
        pass


# ------------------------------------------------------------- without a console window
CONSOLE_LOG_MAX_BYTES = 1_000_000


def console_log(data_dir: Path):
    """pythonw.exe has no console, so sys.stdout and sys.stderr are None: print() does
    nothing and the traceback of a crash is lost. Send both to data/logs/console.log
    (started over once it is big). Returns the file's path, or None if there is a
    console or the file can't be written."""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    path = data_dir / "logs" / "console.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        big = path.is_file() and path.stat().st_size > CONSOLE_LOG_MAX_BYTES
        out = open(path, "w" if big else "a", buffering=1, encoding="utf-8", errors="backslashreplace")
        out.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} MonitorApp started\n")
    except OSError:
        return None
    if sys.stdout is None:
        sys.stdout = out
    if sys.stderr is None:
        sys.stderr = out
    return path


def _main_without_console() -> int:
    """main() for pythonw.exe: nobody sees a traceback or an exit code, so a start (or
    a run) that fails says so in a message box that names console.log."""
    path = console_log(_data_dir(sys.argv[1:]))
    try:
        code = main()
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, str):  # sys.exit("message")
            _console(code)
    except BaseException:
        traceback.print_exc()
        code = 1
    if code is None:
        code = 0
    if not isinstance(code, int):
        code = 1
    if code not in (0, RESTART_EXIT_CODE):
        _error_box("MonitorApp stopped because of a problem."
                   + (f"\n\nThe details are at the end of this file:\n{path}" if path else ""))
    return code


def _error_box(text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "MonitorApp", 0x10)  # MB_ICONERROR
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(_main_without_console() if sys.stdout is None or sys.stderr is None else main())
