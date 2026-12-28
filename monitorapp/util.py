"""Small helpers shared by the whole app."""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger("monitorapp.storage")


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(5)}"


_write_lock = threading.Lock()


def read_json(path: Path, default: Any, *, on_corrupt: Callable[[Path, Path], None] | None = None) -> Any:
    """Read a JSON file; a missing file gives ``default``.

    * A UTF-8 byte-order mark (Notepad, PowerShell) is fine.
    * Content that is not JSON is moved aside to ``<name>.corrupt-<date>-<time>``
      (never overwriting an earlier one), logged, reported to ``on_corrupt(path,
      backup)``, and ``default`` is returned.
    * A file that can't be *opened* is not corrupt: antivirus, OneDrive or a backup
      tool may hold it for a moment. Reading is retried for about 1.5 s, then the
      OSError is raised, so nobody starts from defaults and overwrites the real file.
    """
    for attempt in range(6):
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            break
        except FileNotFoundError:
            return default
        except OSError:
            if attempt == 5:
                raise
            time.sleep(0.1 * (attempt + 1))
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except ValueError as exc:  # not JSON, not UTF-8, or empty
        backup = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
        n = 2
        while backup.exists():
            backup = backup.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}-{n}")
            n += 1
        os.replace(path, backup)  # if even this fails, raise: never return defaults over real data
        log.warning("%s could not be read (%s); moved it to %s", path.name, exc, backup.name)
        if on_corrupt is not None:
            on_corrupt(path, backup)
        return default


def json_text(data: Any, **kwargs: Any) -> str:
    """``json.dumps`` that keeps text readable but is always valid UTF-8: a lone
    surrogate (half an emoji, from a store's JSON) is written as a \\u escape."""
    text = json.dumps(data, ensure_ascii=False, **kwargs)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(data, **kwargs)
    return text


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically (temp file + replace), retrying briefly on Windows
    where antivirus or an open editor can hold the target for a moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json_text(data, indent=2)
    with _write_lock:
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())  # a power cut must not leave an empty file behind
            for attempt in range(6):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def fsync_dir(path: Path) -> None:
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


def scrub_surrogates(value: Any) -> Any:
    """Replace lone surrogates (``"\\ud83d"`` in a store's JSON: half an emoji) in
    every string of a parsed JSON value with U+FFFD, so the text can always be
    encoded, logged and sent on."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
            return value
        except UnicodeEncodeError:
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, list):
        return [scrub_surrogates(v) for v in value]
    if isinstance(value, dict):
        return {scrub_surrogates(k): scrub_surrogates(v) for k, v in value.items()}
    return value


def normalize_url(raw: str, *, default_scheme: str = "https") -> str:
    """Turn ``store.com``, ``store.com/``, ``HTTPS://Store.com/collections/x``
    into a clean absolute URL. Raises ValueError for something that is not a URL."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("URL is empty")
    if "://" not in raw:
        raw = f"{default_scheme}://{raw}"
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc or " " in parts.netloc:
        raise ValueError(f"Not a valid URL: {raw}")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ""))


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def host_of(url: str) -> str:
    host = urlsplit(url).netloc
    return host[4:] if host.startswith("www.") else host


def clamp(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return max(lo, min(hi, v))


def valid_port(value: Any) -> int | None:
    """``value`` as a TCP port a user may choose (1024-65535; "8676" is fine), or None."""
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1024 <= value <= 65535 else None


def truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"
