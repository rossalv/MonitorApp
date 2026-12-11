"""Run MonitorApp:  py main.py   (or double-click run.bat on Windows).

This file is also the safety net for in-app updates (monitorapp/updater.py). The
updater copies every file it replaces to data/updates/backup-<old version>/ and notes
the update in data/updates/pending.json. If the new version then fails before its
server is up, the old files are put back and the old version starts again, once. If
an update was cut off halfway (power cut), the old files are put back before anything
starts. This code is here, with the standard library only, because the new monitorapp
package is the thing that failed: nothing below imports it before deciding.
"""

from __future__ import annotations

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
RESTART_EXIT_CODE = 3  # run.bat / run.sh start MonitorApp again on this exit code
_BACKUP_NAME = re.compile(r"backup-[0-9A-Za-z._-]{1,40}")
_VERSION = re.compile(r"""^__version__\s*=\s*["']([^"'\r\n]+)["']""", re.MULTILINE)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    data_dir = _data_dir(argv)
    _undo_interrupted_update(data_dir, wait=20.0 if "--after-update" in argv else 0.0)
    try:
        return _load_app()(argv)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # SystemExit too: a new version that rejects the old arguments
        if isinstance(exc, SystemExit) and exc.code in (None, 0, RESTART_EXIT_CODE):
            raise
        if not _undo_failed_update(data_dir):
            raise
    return _start_again(argv)


def _load_app():
    from monitorapp.app import main as app_main
    return app_main


# ------------------------------------------------------------------------- the guard
def _undo_interrupted_update(data_dir: Path, wait: float = 0.0) -> None:
    """An update stopped while it was replacing files: put the old ones back. ``wait``:
    how long the copy before may still need to let go of the data folder."""
    pending = _read_pending(data_dir)
    if not pending or pending.get("state") != "installing":
        return
    lock = _lock(data_dir, wait)
    if lock is None:  # the copy that is installing it is still running
        return
    try:
        pending = _read_pending(data_dir)
        if not pending or pending.get("state") != "installing":
            return
        old, new = pending.get("from"), pending.get("to")
        _console(f"\n  The update to {new} was interrupted. Putting {old} back...")
        try:
            restore(data_dir, pending)
        except Exception as exc:
            _console(f"  That didn't work ({exc}). Download MonitorApp again from "
                     "https://github.com/rossalv/MonitorApp/releases")
            return
        _record(data_dir, pending, f"The update to {new} was interrupted, so MonitorApp went back to {old}.")
    finally:
        lock.close()


def _undo_failed_update(data_dir: Path) -> bool:
    """The app failed to start. If it is the version an update just installed (its
    server never came up, or the update would be marked done), put the old files back
    and record why for the UI. Returns True if the old version should start again."""
    pending = _read_pending(data_dir)
    if not pending or pending.get("state") != "installed" or disk_version() != pending.get("to"):
        return False  # not right after an update (or already rolled back once: never loop)
    error = "".join(traceback.format_exception_only(*sys.exc_info()[:2])).strip()[:300]
    old, new = pending.get("from"), pending.get("to")
    lock = _lock(data_dir, 5.0)
    if lock is None:
        return False
    try:
        traceback.print_exc()
        _console(f"\n  MonitorApp {new} didn't start. Putting {old} back...")
        try:
            restore(data_dir, pending)
        except Exception as exc:
            _console(f"  That didn't work ({exc}). Download MonitorApp again from "
                     "https://github.com/rossalv/MonitorApp/releases")
            return False
        _record(data_dir, pending, f"Version {new} didn't start, so MonitorApp went back to {old}.", error)
    finally:
        lock.close()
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
    for rel in put_back:
        _put_back(backup / "files" / rel, root / rel)
    for rel in added:
        try:
            os.remove(root / rel)
        except FileNotFoundError:
            pass
    for rel in sorted(dirs, key=lambda d: d.count("/"), reverse=True):
        try:
            os.rmdir(root / rel)
        except OSError:
            pass


def disk_version(root: Path = ROOT) -> str | None:
    """The __version__ in monitorapp/__init__.py, read as text (never imported)."""
    try:
        m = _VERSION.search((root / "monitorapp" / "__init__.py").read_text("utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    return m[1] if m else None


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
    shutil.copy2(src, tmp)
    for attempt in range(6):  # Windows: antivirus can hold a file for a moment
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if attempt == 5:
                os.remove(tmp)
                raise
            time.sleep(0.1 * (attempt + 1))


def _record(data_dir: Path, pending: dict, message: str, error: str = "") -> None:
    """Mark the update rolled back; the old version shows ``message`` once it is up."""
    pending = {**pending, "state": "rolled_back", "message": message, "error": error}
    path = data_dir / "updates" / "pending.json"
    tmp = path.with_name(f".pending.json.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(pending, indent=2), "utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        _console(f"  Could not note what happened ({exc}).")
    _console(f"  {message}")


def _read_pending(data_dir: Path) -> dict | None:
    try:
        data = json.loads((data_dir / "updates" / "pending.json").read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _data_dir(argv: list[str]) -> Path:
    """The data folder app.py will use (--data-dir, MONITORAPP_DATA or ./data)."""
    found = None
    for i, arg in enumerate(argv):
        if arg == "--data-dir" and i + 1 < len(argv):
            found = Path(argv[i + 1])
        elif arg.startswith("--data-dir="):
            found = Path(arg.split("=", 1)[1])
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


def _start_again(argv: list[str]) -> int:
    """Start the version that was put back: run.bat / run.sh do it on exit code 3;
    otherwise start it from here, once (it won't roll back again)."""
    if os.environ.get("MONITORAPP_LAUNCHER") == "1":
        return RESTART_EXIT_CODE
    cmd = [sys.executable, str(ROOT / "main.py"), *[a for a in argv if a != "--after-update"], "--after-update"]
    kwargs: dict = {"cwd": str(ROOT), "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | \
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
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


if __name__ == "__main__":
    sys.exit(main())
