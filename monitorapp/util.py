"""Small helpers shared by the whole app."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(5)}"


_write_lock = threading.Lock()


def read_json(path: Path, default: Any) -> Any:
    """Read a JSON file, returning ``default`` if it is missing or unreadable.

    A corrupt file is kept aside as ``<name>.corrupt`` so the user's data is
    never silently thrown away.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        try:
            os.replace(path, path.with_suffix(path.suffix + ".corrupt"))
        except OSError:
            pass
        return default


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically (temp file + replace), retrying briefly on Windows
    where antivirus or an open editor can hold the target for a moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    with _write_lock:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))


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


def truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"
