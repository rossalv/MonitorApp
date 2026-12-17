"""In-app updates: find the newest GitHub release of MonitorApp, download it, install
it over the app's own files and restart.

Only the official repository is ever used: ``REPO``, ``API_BASE`` and ``ALLOWED_HOSTS``
are constants that no setting, environment variable or API request can change. Requests
go straight to GitHub (a system HTTPS_PROXY is fine; a task's proxy list never is) with
TLS verified.

Installing from the Python files (on the PC only; not from a git clone):

1. download the release zip (https on GitHub's hosts only, every redirect included; at
   most 40 MB) to ``data/updates/<tag>.zip``
2. check it before touching anything: one top folder, only safe file names, at most
   5000 files and 100 MB unpacked, the files MonitorApp needs, a ``__version__`` (read
   with ``ast``, never run) equal to the tag, and Python files this Python can compile
3. work out what changes (identical files are left alone) and copy every file that will
   be overwritten or deleted to ``data/updates/backup-<old version>/``
4. stop the monitors as Quit does, write ``data/updates/pending.json``, replace the files
   (temp file + os.replace; ``monitorapp/__init__.py``, which holds the version, last),
   delete files the new version doesn't have (only under monitorapp/, tests/ and docs/,
   and never through a link, junction or mount point), then restart. If anything fails,
   the backup is put back and the app restarts on the old version (its monitors were
   stopped).

The data folder, .venv, venv and .git are never read, written or deleted. After the
restart ``after_start()`` reports the result to the UI. If the new version fails before
its server is up, main.py puts the backup back (see there): that code can't live here,
in the package that just failed.

Installing as MonitorApp.exe (a PyInstaller build, see packaging/build_exe.py): the
release's ``MonitorApp.exe`` asset is downloaded instead (via GitHub's API, at most
200 MB, its size and SHA-256 as GitHub lists them), and checked by running it with
``--version-check`` (it must start, and say the tag's version). Windows lets a running
.exe be renamed but not replaced, so the running one becomes ``MonitorApp.old.exe``, the
new one takes its name, and the app restarts into it. The new version deletes the old
.exe once it is up; if it fails before that, main.py swaps them back (see there).
"""

from __future__ import annotations

import ast
import email.utils
import hashlib
import http.client
import json
import logging
import math
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from . import __version__
from .engine import ApiError
from .util import read_json, scrub_surrogates, write_json

log = logging.getLogger("monitorapp.updater")

# Where updates come from. Constants on purpose (tests monkeypatch them).
REPO = "rossalv/MonitorApp"
API_BASE = "https://api.github.com"
# Release files (the .exe) are served from GitHub's own storage hosts after a redirect.
ALLOWED_HOSTS = {"api.github.com", "codeload.github.com", "github.com", "release-assets.githubusercontent.com",
                 "objects.githubusercontent.com"}
SCHEME = "https"  # every request and every redirect hop

# run.bat / run.sh start MonitorApp again on this exit code. Not 3: on Windows abort()
# (a "Fatal Python error") exits with 3, and that must not restart. Never change it:
# the launcher that is running during an update is the OLD version's.
RESTART_EXIT_CODE = 75
APP_ROOT = Path(__file__).resolve().parent.parent  # the folder with main.py and run.bat

FIRST_CHECK_DELAY_S = 20.0  # after the app starts
CHECK_EVERY_S = 24 * 3600.0
RETRY_FAILED_CHECK_S = 3600.0
AUTO_TICK_S = 600.0
MANUAL_CHECK_GAP_S = 60.0
API_TIMEOUT_S = 15.0
DOWNLOAD_TIMEOUT_S = 30.0  # per read
CHECK_DEADLINE_S = 60.0  # in all: a connection that trickles can't hold a check forever
DOWNLOAD_DEADLINE_S = 600.0
MAX_API_BYTES = 1024 * 1024
MAX_DOWNLOAD = 40 * 1024 * 1024
MAX_EXE_DOWNLOAD = 200 * 1024 * 1024
EXE_CHECK_TIMEOUT_S = 120.0  # a one-file .exe unpacks itself first; antivirus scans it
MAX_UNPACKED = 100 * 1024 * 1024
MAX_FILES = 5000
MAX_NOTES = 20_000
RESTART_INFO_MAX_AGE_S = 600.0

REQUIRED_FILES = ("main.py", "run.bat", "run.sh", "requirements.txt", "monitorapp/__init__.py", "monitorapp/app.py")
IGNORED_IN_RELEASE = {"data", ".venv", "venv", ".git"}  # first folder of a path in the zip
KEEP_OUT = (".venv", "venv", ".git")  # never touched in the app folder (nor the data folder)
STALE_DIRS = ("monitorapp", "tests", "docs")  # the only places old files are deleted from

GIT_CLONE = "You're running from a git clone. Run git pull to update."
EXE_ASSET = "MonitorApp.exe"  # the release file the .exe updates from
NO_EXE = "This release has no MonitorApp.exe yet. Try again in a few minutes."
NO_APP_FILES = "MonitorApp can't find its own files to update. Download the new version from GitHub."
ON_PHONE = "Install updates on the computer running MonitorApp."
BUSY_STATES = ("downloading", "verifying", "installing", "restarting")
UNFINISHED = ("installing", "restoring")  # pending.json states main.py still has to undo
NOT_PUT_BACK = ("The last update didn't finish and some of the old files haven't been put back yet. "
                "Restart MonitorApp to put them back, then try again.")

OFFLINE = "Couldn't reach GitHub. Check your internet connection."
TIMED_OUT = "GitHub didn't answer in time. Try again in a minute."
TLS_FAILED = "Couldn't make a secure connection to GitHub. Check that the PC's date and time are right."
JUNK = "GitHub sent an answer MonitorApp didn't understand. Try again later."

_TAG = re.compile(r"v?([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})")  # ASCII digits only
_PLAIN_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
# Windows device names: "nul", "NUL.txt" and "nul .txt" all open the device.
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"{d}{n}" for d in ("COM", "LPT")
                                                                for n in "0123456789¹²³"}
_SHORT_NAME = re.compile(r"~[0-9]")  # an 8.3 alias like VENV~1 could name another folder on Windows
_BAD_CHAR = re.compile(r'[\x00-\x1f\x7f<>:"|?*\\]')
_DRIVE = re.compile(r"[A-Za-z]:")
_SYMLINK = 0o120000


class UpdateError(Exception):
    """A plain-English reason an update step failed."""


# ----------------------------------------------------------------------------- versions
def parse_version(text: Any) -> tuple[int, int, int] | None:
    """``"v1.2.0"`` or ``"1.2.0"`` -> (1, 2, 0). Anything else (``"1.2"``,
    ``"v1.2.0-beta"``) -> None."""
    if not isinstance(text, str):
        return None
    m = _TAG.fullmatch(text)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def version_text(v: tuple[int, int, int]) -> str:
    return ".".join(str(n) for n in v)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: Any, limit: int) -> str:
    text = scrub_surrogates(value) if isinstance(value, str) else ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------------- HTTP
def _check_url(url: str) -> None:
    """Every request and redirect stays on https and GitHub's own hosts."""
    parts = urlsplit(url)
    if parts.scheme != SCHEME or (parts.hostname or "") not in ALLOWED_HOSTS or parts.username or parts.password:
        raise UpdateError(f"GitHub sent the download to another address ({parts.scheme}://{parts.hostname or '?'}), "
                          "so it was stopped")


class _GitHubOnlyRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        _check_url(newurl)  # raised from inside urlopen, before the next hop is requested
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _tls_context() -> ssl.SSLContext:
    """Verified TLS with the system's certificates, plus certifi's when it is installed
    (curl_cffi brings it): a python.org Python on macOS has none of its own."""
    ctx = ssl.create_default_context()
    try:
        import certifi  # type: ignore

        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def _open(url: str, headers: dict, timeout: float):
    """A direct request (system proxy settings only, never a task's proxies), TLS verified."""
    _check_url(url)
    opener = urllib.request.build_opener(_GitHubOnlyRedirects(), urllib.request.HTTPSHandler(context=_tls_context()))
    req = urllib.request.Request(url, headers={"User-Agent": f"MonitorApp/{__version__}", **headers})
    resp = opener.open(req, timeout=timeout)
    _check_url(resp.geturl())
    return resp


def _network_problem(exc: BaseException) -> str:
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLError) or isinstance(exc, ssl.SSLError):
        return TLS_FAILED
    if isinstance(reason, (socket.timeout, TimeoutError)) or isinstance(exc, (socket.timeout, TimeoutError)):
        return TIMED_OUT
    return OFFLINE


MAX_WAIT_SHOWN_S = 3600.0  # GitHub's limit is per hour: a longer wait is shown as an hour


def _number(text: str) -> float | None:
    """A finite number, or None ("nan", "inf" and junk included)."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _seconds_until(retry_after: str) -> float | None:
    """Retry-After is seconds or an HTTP date (RFC 9110). None if it is neither."""
    seconds = _number(retry_after)
    if seconds is not None:
        return seconds
    try:
        when = email.utils.parsedate_to_datetime(retry_after)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds()


def _http_problem(exc: urllib.error.HTTPError) -> str:
    headers = exc.headers or {}
    limited = exc.code == 429 or headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After")
    if exc.code in (403, 429) and limited:
        wait = None
        if headers.get("Retry-After"):
            wait = _seconds_until(headers["Retry-After"])
        elif headers.get("X-RateLimit-Reset"):
            reset = _number(headers["X-RateLimit-Reset"])
            wait = None if reset is None else reset - time.time()
        when = "later"
        if wait is not None:
            minutes = max(1, math.ceil(min(wait, MAX_WAIT_SHOWN_S) / 60))
            when = f"in {minutes} minute{'' if minutes == 1 else 's'}"
        return f"GitHub allows 60 update checks an hour and they're used up for now. Try again {when}."
    return f"GitHub answered with an error (HTTP {exc.code}). Try again later."


def _release_info(data: dict) -> dict | None:
    """The fields MonitorApp uses from a release, or None if it isn't a usable release
    (a draft, a prerelease, or a tag that isn't x.y.z)."""
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name")
    version = parse_version(tag)
    if version is None:
        return None
    text = version_text(version)
    url = data.get("html_url")
    if not (isinstance(url, str) and re.fullmatch(r"https://github\.com/" + re.escape(REPO) + r"/[\w./%-]{1,200}",
                                                 url)):
        url = f"https://github.com/{REPO}/releases/tag/{quote(tag)}"
    published = data.get("published_at")
    return {"tag": tag, "version": text, "name": _clip(data.get("name"), 200) or f"MonitorApp {text}",
            "notes": _clip(data.get("body"), MAX_NOTES), "url": url,
            "published_at": published if isinstance(published, str) and len(published) <= 40 else None,
            "exe": _exe_asset(data.get("assets"))}


def _exe_asset(assets: Any) -> dict | None:
    """The release's MonitorApp.exe: {"id", "size", "sha256" (None if GitHub gave none)},
    or None if it has none (yet: the workflow uploads it after publishing)."""
    for asset in assets if isinstance(assets, list) else []:
        if isinstance(asset, dict) and asset.get("name") == EXE_ASSET and asset.get("state", "uploaded") == "uploaded":
            return _clean_exe(asset)
    return None


def _clean_exe(asset: Any) -> dict | None:
    if not isinstance(asset, dict):
        return None
    aid, size = asset.get("id"), asset.get("size")
    if not (type(aid) is int and aid > 0 and type(size) is int and 0 < size <= MAX_EXE_DOWNLOAD):
        return None
    digest = asset.get("digest") if "digest" in asset else asset.get("sha256")
    if isinstance(digest, str) and digest.startswith("sha256:"):
        digest = digest[7:]
    sha256 = digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None
    return {"id": aid, "size": size, "sha256": sha256}


def fetch_latest(etag: str = "") -> tuple[bool, dict | None, str]:
    """Ask GitHub for the latest release (drafts and prereleases are never "latest").
    Returns (changed, release, etag): changed False means it is the same as for
    ``etag`` (HTTP 304); release None means there is no usable release. Raises
    UpdateError with a plain message."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if etag:
        headers["If-None-Match"] = etag
    deadline = time.monotonic() + CHECK_DEADLINE_S
    try:
        with _open(f"{API_BASE}/repos/{REPO}/releases/latest", headers, API_TIMEOUT_S) as resp:
            raw = b""
            while len(raw) <= MAX_API_BYTES:
                # read1: whatever one recv brings. read() would wait for all 64 KiB, and
                # every byte that trickles in restarts the socket timeout, so the deadline
                # would only be looked at long after it passed.
                chunk = resp.read1(64 * 1024)
                if not chunk:
                    break
                raw += chunk
                if time.monotonic() > deadline:
                    raise UpdateError(TIMED_OUT)
            new_etag = resp.headers.get("ETag") or ""
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 304:
            return False, None, etag
        if exc.code == 404:  # nothing published yet
            return True, None, ""
        raise UpdateError(_http_problem(exc)) from None
    except UpdateError:
        raise
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        raise UpdateError(_network_problem(exc)) from None
    if len(raw) > MAX_API_BYTES:
        raise UpdateError(JUNK)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise UpdateError(JUNK) from None
    if not isinstance(data, dict):
        raise UpdateError(JUNK)
    return True, _release_info(data), new_etag[:200]


def download(tag: str, dest_dir: Path, progress: Callable[[float | None], None] | None = None) -> Path:
    """Download the release's zip to ``dest_dir/<tag>.zip`` (via ``.zip.part``)."""
    if parse_version(tag) is None:
        raise UpdateError("That isn't a release MonitorApp can install")
    return _download(f"{API_BASE}/repos/{REPO}/zipball/{quote(tag)}", {}, dest_dir / f"{tag}.zip", MAX_DOWNLOAD,
                     f"GitHub doesn't have the files for {tag}", progress)


def download_exe(release: dict, dest_dir: Path, progress: Callable[[float | None], None] | None = None) -> Path:
    """Download the release's MonitorApp.exe to ``dest_dir/MonitorApp-<version>.exe``:
    exactly the size GitHub lists, and its SHA-256 when GitHub lists one."""
    asset = _clean_exe(release.get("exe"))
    version = release.get("version")
    if asset is None or parse_version(version) is None:
        raise UpdateError(NO_EXE)
    final = dest_dir / f"MonitorApp-{version}.exe"
    path = _download(f"{API_BASE}/repos/{REPO}/releases/assets/{asset['id']}", {"Accept": "application/octet-stream"},
                     final, MAX_EXE_DOWNLOAD, NO_EXE, progress)
    try:
        size = path.stat().st_size
        if size != asset["size"]:
            raise UpdateError("The download was cut off. Try again")
        if asset["sha256"]:
            digest = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != asset["sha256"]:
                raise UpdateError("The download isn't the file GitHub lists for this release (its checksum differs)")
    except BaseException:
        _remove(path)
        raise
    return path


def _download(url: str, headers: dict, final: Path, limit: int, not_found: str,
              progress: Callable[[float | None], None] | None) -> Path:
    """Download ``url`` to ``final`` (via ``<final>.part``), at most ``limit`` bytes."""
    final.parent.mkdir(parents=True, exist_ok=True)
    part = final.with_name(final.name + ".part")
    too_big = f"The download is bigger than {limit // (1024 * 1024)} MB, far more than a MonitorApp release"
    deadline = time.monotonic() + DOWNLOAD_DEADLINE_S
    try:
        with _open(url, headers, DOWNLOAD_TIMEOUT_S) as resp:
            try:
                total = int(resp.headers.get("Content-Length") or 0) or None
            except ValueError:
                total = None
            if total and total > limit:
                raise UpdateError(too_big)
            got = 0
            if progress:
                progress(0.0 if total else None)
            with open(part, "wb") as fh:
                while True:
                    chunk = resp.read1(64 * 1024)  # not read(): see fetch_latest
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > limit:
                        raise UpdateError(too_big)
                    if time.monotonic() > deadline:
                        raise UpdateError(f"The download was too slow and was stopped after "
                                          f"{round(DOWNLOAD_DEADLINE_S / 60)} minutes. Try again later")
                    fh.write(chunk)
                    if progress and total:
                        progress(min(1.0, got / total))
            if total and got != total:
                raise UpdateError("The download was cut off. Try again")
        os.replace(part, final)
        return final
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 404:
            raise UpdateError(not_found) from None
        raise UpdateError(_http_problem(exc)) from None
    except UpdateError:
        raise
    except http.client.IncompleteRead:
        raise UpdateError("The download was cut off. Try again") from None
    except (urllib.error.URLError, http.client.HTTPException, ValueError) as exc:
        raise UpdateError(_network_problem(exc)) from None
    except OSError as exc:
        if isinstance(exc, (socket.timeout, TimeoutError, ConnectionError)):
            raise UpdateError(_network_problem(exc)) from None
        raise UpdateError(f"Couldn't save the download: {exc.strerror or exc}") from None
    finally:
        try:
            part.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------------------ the .exe
def frozen_exe() -> Path | None:
    """The .exe this copy runs as (a PyInstaller build), or None: run from the Python files."""
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def old_exe_name(exe: Path) -> str:
    """What the running .exe is renamed to during an update: MonitorApp.old.exe."""
    return f"{exe.stem}.old{exe.suffix}"


def exe_version(path: Path) -> str:
    """Start the .exe with --version-check (see main.py): it imports the whole app,
    writes its __version__ to a file and quits. Raises UpdateError if it can't."""
    fd, name = tempfile.mkstemp(prefix="monitorapp-version-", suffix=".txt")
    os.close(fd)
    out = Path(name)
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "cwd": str(path.parent)}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    blocked = "Antivirus may have blocked it: allow MonitorApp.exe, or download it from GitHub"
    try:
        try:
            rc = subprocess.run([str(path), "--version-check", str(out)], timeout=EXE_CHECK_TIMEOUT_S,
                                **kwargs).returncode
        except subprocess.TimeoutExpired:
            raise UpdateError(f"The new MonitorApp.exe didn't answer in time. {blocked}") from None
        except OSError as exc:
            raise UpdateError(f"The new MonitorApp.exe couldn't be started ({exc.strerror or exc}). {blocked}") \
                from None
        try:
            found = out.read_text("utf-8").strip()[:40]
        except (OSError, ValueError):
            found = ""
        if rc != 0 or not found:
            raise UpdateError(f"The new MonitorApp.exe didn't start (exit code {rc}). {blocked}")
        return found
    finally:
        _remove(out)


def check_exe(path: Path, version: str) -> None:
    """A downloaded MonitorApp.exe: a Windows program that starts and is ``version``."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(2)
    except OSError as exc:
        raise UpdateError(f"Couldn't read the download ({exc.strerror or exc}). Antivirus may have removed it") \
            from None
    if head != b"MZ":
        raise UpdateError("The download isn't a Windows program")
    found = exe_version(path)
    if parse_version(found) is None or parse_version(found) != parse_version(version):
        raise UpdateError(f"The MonitorApp.exe in this release says it is {found!r}, not {version}")


def stage_exe(new: Path, exe: Path) -> Path:
    """Copy the checked download next to the running .exe (the same drive, so that
    putting it in place is a rename): ``.MonitorApp.exe.new``."""
    staged = exe.with_name(f".{exe.name}.new")
    try:
        shutil.copyfile(new, staged)
        if os.name != "nt":
            os.chmod(staged, 0o755)
    except OSError as exc:
        _remove(staged)
        raise UpdateError(f"Couldn't write next to MonitorApp.exe ({exc.strerror or exc}). "
                          "Move MonitorApp.exe (with its data folder) to a folder of your own") from None
    return staged


# ------------------------------------------------------------------------- the zip file
@dataclass
class Bundle:
    """A checked release zip: ``files`` maps each path to install ("monitorapp/app.py",
    without GitHub's top folder) to its entry in the zip."""
    path: Path
    version: str
    files: dict[str, zipfile.ZipInfo]


def _not_a_release(why: str) -> UpdateError:
    return UpdateError(f"The download doesn't look like a MonitorApp release ({why})")


def _check_name(info: zipfile.ZipInfo) -> list[str]:
    """The path's parts, or UpdateError if a part could be dangerous on some OS."""
    name, raw = info.filename, info.orig_filename
    shown = repr(raw[:120])
    if "\\" in raw or "\\" in name:
        raise _not_a_release(f"a name has a backslash: {shown}")
    if name.startswith("/") or _DRIVE.match(name):
        raise _not_a_release(f"a path is absolute: {shown}")
    parts = name.split("/")
    if info.is_dir():
        parts = parts[:-1]
    if not parts:
        raise _not_a_release(f"an empty name: {shown}")
    for part in parts:
        if part in ("", ".", ".."):
            raise _not_a_release(f"a path goes outside its folder: {shown}")
        if _BAD_CHAR.search(part):
            raise _not_a_release(f"a name has a character Windows doesn't allow: {shown}")
        if part.endswith((".", " ")):
            raise _not_a_release(f"a name ends with a dot or space: {shown}")
        if part.partition(".")[0].rstrip(" ").upper() in _RESERVED:
            raise _not_a_release(f"a name is reserved on Windows: {shown}")
        if _SHORT_NAME.search(part):
            raise _not_a_release(f"a name looks like a Windows short name: {shown}")
    if (info.external_attr >> 16) & 0o170000 == _SYMLINK:
        raise _not_a_release(f"it contains a link: {shown}")
    if info.flag_bits & 0x1:
        raise _not_a_release(f"a file is encrypted: {shown}")
    return parts


def check_zip(path: Path, expected_version: str) -> Bundle:
    """Check a downloaded release before anything is installed from it."""
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise _not_a_release("not a valid zip file") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise _not_a_release(f"more than {MAX_FILES} files")
        if sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise _not_a_release(f"more than {MAX_UNPACKED // (1024 * 1024)} MB unpacked")
        top: str | None = None
        files: dict[str, zipfile.ZipInfo] = {}
        seen: set[str] = set()  # case-folded: Windows and macOS can't hold both "a" and "A"
        for info in infos:
            parts = _check_name(info)
            if top is None:
                top = parts[0]
            if parts[0] != top or (len(parts) == 1 and not info.is_dir()):
                raise _not_a_release("more than one top folder")
            rest = parts[1:]
            if not rest:
                continue
            folded = "/".join(rest).casefold()
            if folded in seen:
                raise _not_a_release(f"two files named {'/'.join(rest)!r}")
            seen.add(folded)
            if info.is_dir() or rest[0].casefold() in IGNORED_IN_RELEASE:
                continue
            files["/".join(rest)] = info
        folded_files = {rel.casefold() for rel in files}
        for rel in files:
            parents = rel.split("/")[:-1]
            for i in range(1, len(parents) + 1):
                if "/".join(parents[:i]).casefold() in folded_files:
                    raise _not_a_release(f"{'/'.join(parents[:i])!r} is both a file and a folder")
        missing = [f for f in REQUIRED_FILES if f not in files]
        if missing:
            raise _not_a_release(f"{missing[0]} is missing")
        try:
            found = init_version(zf.read(files["monitorapp/__init__.py"]))
            if found != expected_version:
                raise _not_a_release(f"it says it is version {found or '?'}, not {expected_version}")
            for rel, info in files.items():  # reading every file checks its CRC
                with zf.open(info) as fh:
                    data = b"".join(iter(lambda: fh.read(1024 * 1024), b""))
                if rel.endswith(".py") and not rel.startswith("tests/"):
                    _check_compiles(rel, data, expected_version)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, EOFError, OSError, ValueError,
                RuntimeError) as exc:
            raise UpdateError(f"The download is damaged ({type(exc).__name__}). Try again") from None
        return Bundle(path=path, version=expected_version, files=files)


def init_version(source: bytes | str) -> str | None:
    """The version a monitorapp/__init__.py says it is, read with ``ast`` (never run):
    exactly one top-level ``__version__ = "x.y.z"`` and nothing else that sets it.
    None if it isn't that plain."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    sets = [node for node in ast.walk(tree)
            if (isinstance(node, ast.Name) and node.id == "__version__" and not isinstance(node.ctx, ast.Load))
            or (isinstance(node, ast.alias) and (node.asname or node.name) == "__version__")
            or (isinstance(node, (ast.Global, ast.Nonlocal)) and "__version__" in node.names)]
    found = [node.value.value for node in tree.body
             if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id == "__version__" and isinstance(node.value, ast.Constant)
             and isinstance(node.value.value, str)]
    if len(sets) != 1 or len(found) != 1 or not _PLAIN_VERSION.fullmatch(found[0]):
        return None
    return found[0] if version_text(parse_version(found[0])) == found[0] else None  # no "1.02.0"


def _check_compiles(rel: str, data: bytes, version: str) -> None:
    """A Python file of the release that this Python can't even compile (a typo, or
    syntax of a newer Python) would fail at the restart, maybe in main.py itself, which
    holds the crash guard. Compiled only, never run."""
    try:
        compile(data, rel, "exec", dont_inherit=True)
    except SyntaxError as exc:
        where = f"{rel}, line {exc.lineno}" if exc.lineno else rel
        raise UpdateError(f"Version {version} has a file this PC's Python can't run ({where}: {exc.msg})") from None
    except (ValueError, RecursionError, MemoryError, OverflowError) as exc:
        raise UpdateError(f"Version {version} has a file this PC's Python can't run ({rel}: "
                          f"{type(exc).__name__})") from None


# ---------------------------------------------------------------------------- installing
@dataclass
class Plan:
    """What installing a bundle changes in the app folder (paths relative to it)."""
    write: list[str] = field(default_factory=list)  # new or different files; monitorapp/__init__.py last
    added: list[str] = field(default_factory=list)  # the part of ``write`` that doesn't exist yet
    delete: list[str] = field(default_factory=list)  # old files the new version doesn't have
    renamed: list[str] = field(default_factory=list)  # old names of files whose name changes only in case
    dirs_added: list[str] = field(default_factory=list)  # folders to create, parents first
    unchanged: int = 0


INIT_FILE = "monitorapp/__init__.py"  # holds the version: written last, put back last
_MOUNT_POINT_TAG = 0xA0000003  # Windows IO_REPARSE_TAG_MOUNT_POINT: a junction or a mounted drive


def _init_last(rels: list[str]) -> list[str]:
    return [r for r in rels if r != INIT_FILE] + [r for r in rels if r == INIT_FILE]


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _under(real: str, root: str) -> bool:
    return real == root or real.startswith(root.rstrip(os.sep) + os.sep)


def _inside(path: Path, roots: list[str]) -> bool:
    p = _norm(path)
    return any(_under(p, r) for r in roots)


def _keep_out(app_root: Path, data_dir: Path) -> list[str]:
    return [_norm(data_dir)] + [_norm(app_root / name) for name in KEEP_OUT]


def _is_junction(path: str) -> bool:
    """Windows junctions (``mklink /J``) aren't links to os.path.islink."""
    check = getattr(os.path, "isjunction", None)  # Python 3.12+
    if check is not None:
        return check(path)
    try:
        return getattr(os.lstat(path), "st_reparse_tag", 0) == _MOUNT_POINT_TAG
    except OSError:
        return False


def _mount_points() -> set[str]:
    """Linux: every mount point. A bind mount from the same disk looks like a plain
    folder otherwise (os.path.ismount only sees a change of disk)."""
    try:
        with open("/proc/self/mountinfo", "rb") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return set()
    points = set()
    for line in lines:
        fields = line.split(b" ")
        if len(fields) > 4:
            raw = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
            points.add(os.path.normcase(os.fsdecode(raw)))
    return points


class _Fence:
    """Where an install may write and delete: inside the app folder, outside data/, .venv,
    venv and .git, and never through a link, a junction or a mount point (a folder there
    could be the user's own files somewhere else)."""

    def __init__(self, app_root: Path, data_dir: Path):
        self.root = _norm(app_root)
        self.keep_out = _keep_out(app_root, data_dir)
        self.mounts = _mount_points()

    def foreign(self, path: Path) -> bool:
        p = str(path)
        if os.path.islink(p) or _is_junction(p) or os.path.ismount(p):
            return True
        real = _norm(p)
        return (real in self.mounts and real != self.root) or not _under(real, self.root) \
            or any(_under(real, k) for k in self.keep_out)


def _same_bytes(path: Path, data: bytes) -> bool:
    try:
        if path.stat().st_size != len(data):
            return False
        return path.read_bytes() == data
    except OSError:
        return False


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def plan_install(bundle: Bundle, app_root: Path, data_dir: Path) -> Plan:
    """Compare the bundle with the app folder. Reads the app's files, changes nothing."""
    fence = _Fence(app_root, data_dir)
    plan = Plan()
    new_dirs: set[str] = set()
    kept: set[tuple[int, int]] = set()  # the files the release has (whatever case the disk gives their names)
    listings: dict[Path, list[str]] = {}

    def disk_name(target: Path) -> str:
        """The name the disk has for an existing file: on Windows and macOS it can differ
        from ``target``'s in case."""
        if target.parent not in listings:
            try:
                listings[target.parent] = os.listdir(target.parent)
            except OSError:
                listings[target.parent] = []
        names = listings[target.parent]
        if target.name in names:
            return target.name
        same = [n for n in names if n.casefold() == target.name.casefold()]
        return same[0] if len(same) == 1 else target.name

    try:
        with zipfile.ZipFile(bundle.path) as zf:
            for rel, info in sorted(bundle.files.items()):
                target = app_root / rel
                if _inside(target, fence.keep_out):
                    continue
                parts = rel.split("/")
                for i in range(1, len(parts)):
                    folder = app_root.joinpath(*parts[:i])
                    if folder.is_symlink() or (folder.exists() and (not folder.is_dir() or fence.foreign(folder))):
                        raise UpdateError(f"{'/'.join(parts[:i])} is in the way of the new files")
                    if not folder.exists():
                        new_dirs.add("/".join(parts[:i]))
                if target.is_symlink() or (target.exists() and not target.is_file()):
                    raise UpdateError(f"{rel} is in the way of the new files")
                if target.exists():
                    old_name = disk_name(target)
                    if old_name != target.name:  # only the case changes: remove the old name first
                        plan.renamed.append("/".join(parts[:-1] + [old_name]))
                        plan.added.append(rel)
                        plan.write.append(rel)
                        continue
                    ident = _identity(target)
                    if ident:
                        kept.add(ident)
                    if _same_bytes(target, zf.read(info)):
                        plan.unchanged += 1
                        continue
                else:
                    plan.added.append(rel)
                plan.write.append(rel)
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError(f"Couldn't read the files: {getattr(exc, 'strerror', None) or exc}") from None
    plan.write = _init_last(plan.write)
    plan.dirs_added = sorted(new_dirs, key=lambda d: (d.count("/"), d))
    folded = {rel.casefold() for rel in bundle.files}
    renamed = set(plan.renamed)
    for top in STALE_DIRS:
        base = app_root / top
        if not base.is_dir() or fence.foreign(base):
            continue
        for folder, dirs, names in os.walk(base):  # links, junctions and mounts are never followed
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not fence.foreign(Path(folder, d)))
            for name in sorted(names):
                path = Path(folder, name)
                rel = path.relative_to(app_root).as_posix()
                if rel in bundle.files or rel in renamed or path.is_symlink() or not path.is_file() \
                        or not _under(_norm(path), fence.root) or _inside(path, fence.keep_out):
                    continue
                ident = _identity(path)
                if ident in kept if ident else rel.casefold() in folded:
                    continue  # the same file as one the release has, its name cased differently
                plan.delete.append(rel)
    return plan


def _retry(fn: Callable[[], Any]) -> Any:
    """Windows: antivirus or an indexer can hold a file for a moment."""
    for attempt in range(6):
        try:
            return fn()
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.1 * (attempt + 1))


def _replace(src: Path, dst: Path) -> None:
    _retry(lambda: os.replace(src, dst))


def _remove(path: Path) -> None:
    try:
        _retry(lambda: os.remove(path))
    except FileNotFoundError:
        pass


def _write_file(target: Path, data: bytes, executable: bool) -> None:
    """Write via a temp file in the same folder and os.replace (never half a file)."""
    tmp = target.with_name(f".{target.name}.update-{os.getpid()}.tmp")
    try:
        mode = target.stat().st_mode & 0o777 if target.exists() else None
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt" and (mode is not None or executable):
            os.chmod(tmp, (mode if mode is not None else 0o644) | (0o111 if executable else 0))
        _replace(tmp, target)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _copy_back(src: Path, dst: Path) -> None:
    if dst.exists() and not dst.is_symlink() and dst.is_file():
        try:
            if src.stat().st_size == dst.stat().st_size and src.read_bytes() == dst.read_bytes():
                return
        except OSError:
            pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.restore-{os.getpid()}.tmp")
    try:
        shutil.copy2(src, tmp)
        _replace(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _fsync_file(path: Path) -> None:
    """Make a copied file's bytes reach the disk (Windows needs a writable handle)."""
    with open(path, "rb+") as fh:
        os.fsync(fh.fileno())


def _fsync_dir(path: Path) -> None:
    """Make a folder's new entries reach the disk. POSIX only: Windows can't open a
    folder this way (NTFS keeps its folder entries in its journal). Some file systems
    refuse it; the files themselves were already synced."""
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def backup_name(version: str) -> str:
    return "backup-" + (re.sub(r"[^0-9A-Za-z._-]", "_", version)[:40] or "old")


def unfinished_pending(updates_dir: Path) -> dict | None:
    """``pending.json`` if it is still "installing" or "restoring": main.py hasn't put
    the old files back yet, and its backup is the only good copy of them. Read without
    side effects (read_json would move a damaged file aside)."""
    try:
        pending = json.loads((updates_dir / "pending.json").read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None
    return pending if isinstance(pending, dict) and pending.get("state") in UNFINISHED else None


def make_backup(plan: Plan, app_root: Path, updates_dir: Path, old_version: str, new_version: str) -> str:
    """Copy every file the install will overwrite or delete to
    ``updates_dir/backup-<old version>/files/`` and describe the install in its
    ``backup.json`` (main.py's crash guard reads it). Returns the backup's folder name.

    Everything is synced to the disk before it returns, so before pending.json says
    "installing": after a power cut mid-install the backup must not be empty files."""
    name = backup_name(old_version)
    backup = updates_dir / name
    pending = unfinished_pending(updates_dir)
    if pending is not None and pending.get("backup") == name:
        # Rebuilding it from the half-updated files would lose the only good copy.
        raise UpdateError(NOT_PUT_BACK)
    try:
        if backup.exists():
            shutil.rmtree(backup)
        files = backup / "files"
        added = set(plan.added)
        replaced = [rel for rel in plan.write if rel not in added]
        deleted = plan.renamed + plan.delete
        folders = {backup, files}
        for rel in replaced + deleted:
            dst = files / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(app_root / rel, dst)
            _fsync_file(dst)
            folders.update(p for p in dst.parents if p != backup and backup in p.parents)
        write_json(backup / "backup.json", {"from": old_version, "to": new_version, "created": now_iso(),
                                            "replaced": replaced, "deleted": deleted, "added": plan.added,
                                            "dirs_added": plan.dirs_added})  # synced by write_json
        for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True) + [updates_dir]:
            _fsync_dir(folder)
    except OSError as exc:
        shutil.rmtree(backup, ignore_errors=True)
        raise UpdateError(f"Couldn't make a backup of the current version: {exc.strerror or exc}") from None
    return name


class InstallFailed(Exception):
    def __init__(self, reason: str, restored: bool):
        super().__init__(reason)
        self.reason, self.restored = reason, restored


def apply_install(bundle: Bundle, plan: Plan, app_root: Path, backup_files: Path) -> None:
    """Remove the old names of renamed files, write the new files (the version last),
    then delete the stale ones. On any error, put back what was done so far from the
    backup and raise InstallFailed (``restored`` False if even that failed: main.py
    tries again at the next start)."""
    written: list[str] = []
    deleted: list[str] = []
    made: list[str] = []
    doing = ""
    try:
        with zipfile.ZipFile(bundle.path) as zf:
            for rel in plan.dirs_added:
                doing = f"create the folder {rel}"
                os.mkdir(app_root / rel)
                made.append(rel)
            for rel in plan.renamed:  # Windows / macOS: else the new name would keep the old case
                doing = f"rename {rel}"
                _remove(app_root / rel)
                deleted.append(rel)
            for rel in _init_last(plan.write):
                doing = f"write {rel}"
                info = bundle.files[rel]
                executable = info.create_system == 3 and bool((info.external_attr >> 16) & 0o100)
                _write_file(app_root / rel, zf.read(info), executable)
                written.append(rel)
            for rel in plan.delete:
                doing = f"remove {rel}"
                _remove(app_root / rel)
                deleted.append(rel)
    except Exception as exc:
        why = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
        reason = f"Couldn't {doing} ({why})" if doing else str(why)
        current = doing
        log.warning("Install failed at %s; putting the old files back", current, exc_info=True)
        added = set(plan.added)
        problems = 0
        # New files go first (a renamed file's new name is the old one's on Windows), the
        # version file last.
        undo = [rel for rel in reversed(written) if rel in added] + \
            _init_last([rel for rel in reversed(written) if rel not in added] + deleted)
        for rel in undo:
            try:
                if rel in added:
                    _remove(app_root / rel)
                else:
                    _copy_back(backup_files / rel, app_root / rel)
            except OSError:
                log.exception("Could not put back %s", rel)
                problems += 1
        for rel in reversed(made):
            try:
                os.rmdir(app_root / rel)
            except OSError:
                pass
        raise InstallFailed(reason, restored=problems == 0) from None


# ------------------------------------------------------------------- restart bookkeeping
def save_restart_info(data_dir: Path, window: str, port: int) -> None:
    """Before restarting: how the window was shown ("browser": it stays open and
    reconnects; "webview"/"none") and the port it is connected to."""
    try:
        write_json(data_dir / "updates" / "restart.json", {"window": window, "port": port, "at": time.time()})
    except OSError:
        log.exception("Could not save the restart info")


def read_restart_info(data_dir: Path) -> dict | None:
    """What a copy that just restarted itself left behind (None if nothing recent)."""
    try:
        info = read_json(data_dir / "updates" / "restart.json", None)
    except OSError:
        return None
    if not (isinstance(info, dict) and isinstance(info.get("at"), (int, float))
            and 0 <= time.time() - info["at"] < RESTART_INFO_MAX_AGE_S):
        return None
    port = info.get("port")
    return {"window": info.get("window"), "port": port if isinstance(port, int) and 0 < port < 65536 else None}


def clear_restart_info(data_dir: Path) -> None:
    _remove(data_dir / "updates" / "restart.json")


# ------------------------------------------------------------------------------ Updater
class Updater:
    """Update checks, the install worker and the state the UI shows (``status()``).
    ``stop_monitors`` and ``on_restart`` are set by app.py."""

    def __init__(self, data_dir: Path, *, get_settings: Callable[[], dict] | None = None,
                 publish: Callable[[str, Any], None] | None = None,
                 log_fn: Callable[[str, str], Any] | None = None, app_root: Path | None = None,
                 current: str | None = None, first_delay: float = FIRST_CHECK_DELAY_S,
                 tick: float = AUTO_TICK_S, exe: Path | None = None):
        self.data_dir = Path(data_dir)
        self.updates_dir = self.data_dir / "updates"
        self.cache_file = self.data_dir / "update.json"
        self.pending_file = self.updates_dir / "pending.json"
        self.app_root = Path(app_root) if app_root is not None else APP_ROOT
        self._exe_path = Path(exe) if exe is not None else None  # tests; else frozen_exe()
        self.current = current or __version__
        self._get_settings = get_settings or (lambda: {})
        self._publish_fn = publish or (lambda event, data: None)
        self._log_fn = log_fn or (lambda level, msg: None)
        self.stop_monitors: Callable[[], None] = lambda: None
        self.on_restart: Callable[[], None] = lambda: None
        self.first_delay, self.tick = first_delay, tick
        self._lock = threading.RLock()
        self._check_lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = False
        self._checking = False
        self._check_error: str | None = None
        self._last_attempt: float | None = None  # monotonic
        self._install: dict = {"state": "idle", "progress": None, "error": None}
        self._last_progress = (-1.0, 0.0)  # (fraction, monotonic) last published
        self._worker: threading.Thread | None = None
        self._auto_thread: threading.Thread | None = None
        try:
            cache = read_json(self.cache_file, {})
        except OSError:
            cache = {}
        self._cache = self._clean_cache(cache)

    # -- state -----------------------------------------------------------------------
    @staticmethod
    def _clean_cache(cache: Any) -> dict:
        cache = cache if isinstance(cache, dict) else {}
        latest = cache.get("latest")
        if not (isinstance(latest, dict) and parse_version(latest.get("tag")) is not None
                and all(isinstance(latest.get(k), str) for k in ("version", "name", "notes", "url"))):
            latest = None
        else:
            latest = {**latest, "exe": _clean_exe(latest.get("exe"))}
        result = cache.get("last_result")
        if not (isinstance(result, dict) and isinstance(result.get("message"), str)):
            result = None
        skipped = cache.get("skipped")
        last_checked = cache.get("last_checked")
        return {"last_checked": last_checked if isinstance(last_checked, str) else None,
                "etag": cache.get("etag") if isinstance(cache.get("etag"), str) else "",
                "latest": latest,
                "skipped": skipped if parse_version(skipped) is not None else None,
                "last_result": {"ok": result.get("ok") is True, "from": str(result.get("from") or ""),
                                "to": str(result.get("to") or ""), "message": result["message"]} if result else None}

    def _save_cache(self) -> None:
        try:
            write_json(self.cache_file, self._cache)
        except OSError:
            log.exception("Could not save update.json")

    def exe(self) -> Path | None:
        """The .exe to update, or None: this copy runs from the Python files."""
        return self._exe_path or frozen_exe()

    def cannot_install_reason(self) -> str | None:
        if unfinished_pending(self.updates_dir) is not None:
            return NOT_PUT_BACK
        if self.exe() is not None:
            return None
        if (self.app_root / ".git").exists():
            return GIT_CLONE
        if not ((self.app_root / "main.py").is_file() and (self.app_root / "monitorapp").is_dir()):
            return NO_APP_FILES
        return None

    def _available(self) -> bool:
        latest = self._cache["latest"]
        current = parse_version(self.current)
        return bool(latest and current and parse_version(latest["version"]) > current)

    def status(self, remote: bool = False) -> dict:
        reason = ON_PHONE if remote else self.cannot_install_reason()
        with self._lock:
            latest = self._cache["latest"]
            return {
                "current": self.current,
                "auto_check": self._get_settings().get("update_check", True) is not False,
                "checking": self._checking,
                "last_checked": self._cache["last_checked"],
                "check_error": self._check_error,
                "latest": {k: latest[k] for k in ("version", "name", "notes", "url", "published_at")}
                if latest else None,
                "available": self._available(),
                "skipped": self._cache["skipped"],
                "install": dict(self._install),
                "can_install": reason is None,
                "cannot_install_reason": reason,
                "last_result": dict(self._cache["last_result"]) if self._cache["last_result"] else None,
            }

    def publish(self) -> None:
        self._publish_fn("update", self.status())

    def _log(self, level: str, msg: str) -> None:
        try:
            self._log_fn(level, msg)
        except Exception:
            log.exception("could not log %r", msg)

    # -- checking ----------------------------------------------------------------------
    def check(self, manual: bool = True) -> dict:
        """Ask GitHub now (a manual check at most once a minute: sooner gives the last
        result). Returns the status."""
        with self._check_lock:
            if manual and self._last_attempt is not None and \
                    time.monotonic() - self._last_attempt < MANUAL_CHECK_GAP_S:
                return self.status()
            self._last_attempt = time.monotonic()
            with self._lock:
                self._checking = True
                etag = self._cache["etag"]
                known = self._cache["latest"]["version"] if self._cache["latest"] else None
            self.publish()
            error = None
            try:
                changed, release, new_etag = fetch_latest(etag)
            except UpdateError as exc:
                error = str(exc)
            except Exception as exc:  # a bug: say so, don't crash the thread
                log.exception("Update check failed")
                error = f"The update check failed ({type(exc).__name__}). Try again later."
            with self._lock:
                self._checking = False
                self._check_error = error
                if error is None:
                    self._cache["last_checked"] = now_iso()
                    if changed:
                        self._cache["latest"], self._cache["etag"] = release, new_etag
                    self._save_cache()
                available = self._available()
                latest = self._cache["latest"]
            if error:
                self._log("info", f"Update check: {error}")
            elif available and latest["version"] != known:
                self._log("info", f"MonitorApp {latest['version']} is available (you have {self.current}). "
                                  "See Settings → Updates.")
            self.publish()
            return self.status()

    def start(self) -> None:
        """Check soon after the app starts, then every 24 h, while update_check is on."""
        self._auto_thread = threading.Thread(target=self._auto, name="update-check", daemon=True)
        self._auto_thread.start()

    def settings_changed(self) -> None:
        self.publish()
        self._wake.set()

    def _auto(self) -> None:
        if self._sleep(self.first_delay):
            return
        next_check = 0.0
        while not self._closed:
            # Not while an install is busy; after a failed one, checks go on as before.
            if self._get_settings().get("update_check", True) is not False and time.monotonic() >= next_check \
                    and self._install["state"] not in BUSY_STATES:
                self.check(manual=False)
                next_check = time.monotonic() + (RETRY_FAILED_CHECK_S if self._check_error else CHECK_EVERY_S)
            if self._sleep(self.tick):
                return

    def _sleep(self, seconds: float) -> bool:
        self._wake.wait(seconds)
        self._wake.clear()
        return self._closed

    def close(self, wait: float = 60.0) -> None:
        """At quit: stop checking, don't start installing, and let an install that is
        already changing files finish."""
        with self._lock:
            self._closed = True
            installing = self._install["state"] == "installing"
        self._wake.set()
        worker = self._worker
        if installing and worker is not None and worker.is_alive():
            worker.join(wait)

    # -- skipping and results ------------------------------------------------------------
    def skip(self, version: Any) -> dict:
        parsed = parse_version(version)
        if parsed is None:
            raise ApiError("Send the version to skip, like 1.2.0")
        with self._lock:
            self._cache["skipped"] = version_text(parsed)
            self._save_cache()
        self.publish()
        return self.status()

    def unskip(self) -> dict:
        with self._lock:
            self._cache["skipped"] = None
            self._save_cache()
        self.publish()
        return self.status()

    def dismiss_result(self) -> dict:
        with self._lock:
            self._cache["last_result"] = None
            self._save_cache()
        self.publish()
        return self.status()

    def _set_result(self, ok: bool, old: str, new: str, message: str) -> None:
        with self._lock:
            self._cache["last_result"] = {"ok": ok, "from": old, "to": new, "message": message}
            self._save_cache()

    # -- installing ----------------------------------------------------------------------
    def install(self, version: Any) -> dict:
        """Start downloading and installing ``version`` (must be the available latest)."""
        if parse_version(version) is None:
            raise ApiError("Send the version to install, like 1.2.0")
        reason = self.cannot_install_reason()
        if reason:
            raise ApiError(reason, 409)
        with self._lock:
            if self._install["state"] in BUSY_STATES:
                raise ApiError("An update is already being installed.", 409)
            latest = self._cache["latest"]
            if not (latest and self._available() and parse_version(version) == parse_version(latest["version"])):
                raise ApiError(f"{version_text(parse_version(version))} isn't the newest version. "
                               "Check for updates again.", 409)
            release = dict(latest)
            self._install = {"state": "downloading", "progress": None, "error": None}
            self._last_progress = (-1.0, 0.0)
            worker = self._install_exe_worker if self.exe() is not None else self._install_worker
            self._worker = threading.Thread(target=worker, args=(release,), name="update-install", daemon=True)
            self._worker.start()
        self.publish()
        return self.status()

    def _set_install(self, state: str, progress: float | None = None, error: str | None = None) -> None:
        with self._lock:
            self._install = {"state": state, "progress": progress, "error": error}
        self.publish()

    def _progress(self, fraction: float | None) -> None:
        """Publish the download's progress: at the start, the end, and in between at
        most every 0.2 s and 1 %."""
        last, at = self._last_progress
        now = time.monotonic()
        if fraction is not None and 0 < fraction < 1 and (fraction - last < 0.01 or now - at < 0.2):
            return
        self._last_progress = (fraction or 0.0, now)
        self._set_install("downloading", None if fraction is None else round(fraction, 3))

    def _install_worker(self, release: dict) -> None:
        tag, version = release["tag"], release["version"]
        zip_path: Path | None = None
        self._log("info", f"Downloading MonitorApp {version}...")
        try:
            zip_path = download(tag, self.updates_dir, self._progress)
            self._set_install("verifying")
            bundle = check_zip(zip_path, version)
            with self._lock:  # close() looks at the state under this lock too
                if self._closed:
                    raise UpdateError("MonitorApp was closed")
                self._install = {"state": "installing", "progress": None, "error": None}
            self.publish()
            reason = self.cannot_install_reason()
            if reason:
                raise UpdateError(reason)
            plan = plan_install(bundle, self.app_root, self.data_dir)
            backup = make_backup(plan, self.app_root, self.updates_dir, self.current, version)
        except Exception as exc:
            if not isinstance(exc, UpdateError):
                log.exception("Update failed")
            message = _failed(str(exc) if isinstance(exc, UpdateError) else f"{type(exc).__name__}: {exc}")
            self._log("error", message)
            self._set_install("failed", error=message)
            if zip_path is not None:
                _remove(zip_path)
            return
        # Point of no return for the monitors: from here the app restarts whatever happens.
        try:
            self.stop_monitors()
        except Exception:
            log.exception("Could not stop the monitors cleanly")
        self._apply(bundle, plan, backup, version)
        _remove(zip_path)
        self._set_install("restarting")
        time.sleep(0.5)  # let the "restarting" event reach the window
        self.on_restart()

    def _apply(self, bundle: Bundle, plan: Plan, backup: str, version: str) -> bool:
        pending = {"from": self.current, "to": version, "backup": backup, "state": "installing", "at": now_iso()}
        try:
            write_json(self.pending_file, pending)
        except OSError as exc:
            message = _failed(f"Couldn't write to the data folder: {exc.strerror or exc}")
            self._log("error", message)
            self._set_result(False, self.current, version, message)
            return False
        try:
            apply_install(bundle, plan, self.app_root, self.updates_dir / backup / "files")
        except InstallFailed as exc:
            if exc.restored:
                _remove(self.pending_file)
                message = _failed(exc.reason)
            else:  # pending.json stays "installing": main.py puts the backup back at the next start
                message = (f"Update failed: {exc.reason.rstrip('.')}. Some files couldn't be put back yet; "
                           "MonitorApp puts them back when it starts again.")
            self._log("error", message)
            self._set_result(False, self.current, version, message)
            return False
        pending["state"] = "installed"
        try:
            write_json(self.pending_file, pending)
        except OSError:
            log.exception("Could not mark the update as installed")
        changed = len(plan.write)
        removed = f", {len(plan.delete)} old file{'' if len(plan.delete) == 1 else 's'} removed" if plan.delete else ""
        self._log("info", f"Installed MonitorApp {version}: {changed} file{'' if changed == 1 else 's'} "
                          f"updated{removed}. The old files are kept in updates/{backup} in the data folder. "
                          "Restarting...")
        if plan.delete:
            shown = ", ".join(plan.delete[:10]) + (f" and {len(plan.delete) - 10} more" if len(plan.delete) > 10
                                                    else "")
            self._log("info", f"Removed (not in {version}): {shown}")
        return True

    def _install_exe_worker(self, release: dict) -> None:
        version = release["version"]
        exe = self.exe()
        assert exe is not None
        new: Path | None = None
        staged: Path | None = None
        self._log("info", f"Downloading MonitorApp {version}...")
        try:
            if not release.get("exe"):
                raise UpdateError(NO_EXE)
            new = download_exe(release, self.updates_dir, self._progress)
            self._set_install("verifying")
            check_exe(new, version)
            with self._lock:
                if self._closed:
                    raise UpdateError("MonitorApp was closed")
                self._install = {"state": "installing", "progress": None, "error": None}
            self.publish()
            staged = stage_exe(new, exe)
        except Exception as exc:
            if not isinstance(exc, UpdateError):
                log.exception("Update failed")
            message = _failed(str(exc) if isinstance(exc, UpdateError) else f"{type(exc).__name__}: {exc}")
            self._log("error", message)
            self._set_install("failed", error=message)
            for path in (new, staged):
                if path is not None:
                    _remove(path)
            return
        try:
            self.stop_monitors()
        except Exception:
            log.exception("Could not stop the monitors cleanly")
        self._apply_exe(exe, staged, version)
        _remove(new)
        self._set_install("restarting")
        time.sleep(0.5)
        self.on_restart()

    def _apply_exe(self, exe: Path, staged: Path, version: str) -> bool:
        """Rename the running .exe to MonitorApp.old.exe and put the new one in its place."""
        old = exe.with_name(old_exe_name(exe))
        pending = {"kind": "exe", "from": self.current, "to": version, "exe": exe.name, "old": old.name,
                   "state": "installing", "at": now_iso()}

        def failed(reason: str) -> bool:
            message = _failed(reason)
            self._log("error", message)
            self._set_result(False, self.current, version, message)
            _remove(staged)
            return False

        try:
            write_json(self.pending_file, pending)
        except OSError as exc:
            return failed(f"Couldn't write to the data folder: {exc.strerror or exc}")
        try:
            _remove(old)  # left over from an update that couldn't delete it
            _replace(exe, old)
        except OSError as exc:
            _remove(self.pending_file)
            return failed(f"Couldn't rename MonitorApp.exe ({exc.strerror or exc})")
        try:
            _replace(staged, exe)
        except OSError as exc:
            try:
                _replace(old, exe)
            except OSError:  # pending.json stays "installing"; the message says what to do
                message = (f"Update failed: couldn't put the new MonitorApp.exe in place ({exc.strerror or exc}), "
                           f"nor the old one back. Start {old.name} in {exe.parent} and rename it {exe.name}.")
                self._log("error", message)
                self._set_result(False, self.current, version, message)
                _remove(staged)
                return False
            _remove(self.pending_file)
            return failed(f"Couldn't put the new MonitorApp.exe in place ({exc.strerror or exc})")
        pending["state"] = "installed"
        try:
            write_json(self.pending_file, pending)
        except OSError:
            log.exception("Could not mark the update as installed")
        self._log("info", f"Installed MonitorApp {version}. Restarting...")
        return True

    # -- after a restart -------------------------------------------------------------------
    def after_start(self) -> dict | None:
        """Once the server is up: finish what the last update left in pending.json (mark
        it done, keep the result for the UI, delete older backups). Returns the result."""
        try:
            pending = read_json(self.pending_file, None)
        except OSError:
            return None
        if not isinstance(pending, dict) or pending.get("state") == "done":
            self._remove_downloads()  # a download cut off by quitting
            return None
        old, new = str(pending.get("from") or "?"), str(pending.get("to") or "?")
        state = pending.get("state")
        if state in ("installing", "restoring") and pending.get("kind") != "exe":
            # main.py couldn't put the old files back before this start (it said why in the
            # console). It tries again at every start, so this isn't done: keep the backup.
            message = (f"The update to {new} didn't work and some of {old}'s files couldn't be put back yet. "
                       "MonitorApp tries again the next time it starts. If this keeps happening, download "
                       "MonitorApp again from GitHub; your data folder is kept.")
            self._log("error", message)
            self._set_result(False, old, new, message)
            self.publish()
            return dict(self._cache["last_result"])
        if state == "installed" and parse_version(self.current) is not None \
                and parse_version(self.current) == parse_version(new):
            ok, message = True, f"Updated to {new}"
            self._log("info", f"Updated MonitorApp from {old} to {new}")
        elif state == "rolled_back":
            ok = False
            message = str(pending.get("message") or f"Version {new} didn't start, so MonitorApp went back to {old}.")
            self._log("error", message)
        else:
            ok, message = False, f"The update to {new} didn't finish. MonitorApp is on {self.current}."
            self._log("warning", message)
        self._set_result(ok, old, new, message)
        pending["state"] = "done"
        try:
            write_json(self.pending_file, pending)
        except OSError:
            log.exception("Could not mark the update as done")
        backup = pending.get("backup")
        self.prune(backup if isinstance(backup, str) else None)
        if pending.get("kind") == "exe":
            self._remove_old_exes(pending)
        self.publish()
        return dict(self._cache["last_result"])

    def _remove_old_exes(self, pending: dict) -> None:
        """After an .exe update: delete the .exe it replaced (or, after going back, the one
        that failed). The copy that ran it may take a moment to let go of the file."""
        exe = self.exe()
        if exe is None:
            return
        names = [pending.get("old"), pending.get("failed")]
        paths = [exe.with_name(n) for n in names
                 if isinstance(n, str) and n.lower().endswith(".exe") and n == Path(n).name
                 and n.lower() != exe.name.lower()]

        def remove() -> None:
            for _ in range(60):
                left = []
                for path in paths:
                    try:
                        os.remove(path)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        left.append(path)
                if not left:
                    return
                paths[:] = left
                time.sleep(0.5)
            log.warning("Could not delete %s", ", ".join(str(p) for p in paths))

        if paths:
            threading.Thread(target=remove, name="remove-old-exe", daemon=True).start()

    def prune(self, keep: str | None = None) -> None:
        """Delete old backups (keep ``keep``, else the newest) and leftover downloads."""
        try:
            entries = list(self.updates_dir.iterdir())
        except OSError:
            return
        backups = sorted((p for p in entries if p.is_dir() and p.name.startswith("backup-")),
                         key=lambda p: p.stat().st_mtime)
        if keep is None and backups:
            keep = backups[-1].name
        for path in backups:
            if path.name != keep:
                shutil.rmtree(path, ignore_errors=True)
        self._remove_downloads()

    def _remove_downloads(self) -> None:
        try:
            entries = list(self.updates_dir.iterdir())
        except OSError:
            return
        for path in entries:
            if path.is_file() and path.name.endswith((".zip", ".zip.part", ".exe", ".exe.part")):
                _remove(path)


def _failed(reason: str) -> str:
    return f"Update failed: {reason.rstrip('.')}. Nothing was changed."
