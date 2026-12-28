"""JSON files under the data folder: settings, tasks, proxy lists, alert history
and each task's monitor state (so a restart does not re-ping old products)."""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from .autobuy import normalize_valor_url
from .util import read_json, valid_port, write_json

DEFAULT_SETTINGS: dict[str, Any] = {
    "webhook_url": "",
    "webhook_username": "MonitorApp",
    "webhook_avatar_url": "",
    "webhook_content": "",          # e.g. "@everyone" or "<@&roleid>"
    "default_delay_ms": 5000,
    "http_client": "auto",          # auto | curl_cffi | urllib
    "impersonate": "chrome",        # chrome | edge | safari | firefox
    "request_timeout_s": 20,
    "resume_on_launch": True,
    "theme": "system",              # system | dark | light
    "sound": False,                 # soft chime in the UI on every alert
    "desktop_notifications": False,
    "remote_access": False,         # phone access: a second listener on the network for paired phones
    "remote_port": 8676,            # its port (1024-65535, not the dashboard's own port)
    "remote_tailscale_only": False, # phone access only from Tailscale addresses (100.64.0.0/10)
    "update_check": True,           # look for a new MonitorApp release on GitHub at start and once a day
    "valor_url": "",                # http://host:port of Valor, for auto-buy once; empty = auto-buy is off
}

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Storage:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.state_dir = self.dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.set_aside: list[tuple[str, str]] = []  # (file, backup) of data files that were not JSON

    # -- generic -----------------------------------------------------------------
    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def load(self, name: str, default: Any) -> Any:
        """Raises OSError if the file exists but can't be read (see ``read_json``)."""
        with self._lock:
            return read_json(self._path(name), default,
                             on_corrupt=lambda path, backup: self.set_aside.append((path.name, backup.name)))

    def save(self, name: str, data: Any) -> None:
        with self._lock:
            write_json(self._path(name), data)

    def delete(self, name: str) -> None:
        with self._lock:
            _remove(self._path(name))

    # -- settings ----------------------------------------------------------------
    def load_settings(self) -> dict:
        data = self.load("settings", {})
        merged = dict(DEFAULT_SETTINGS)
        if isinstance(data, dict):
            merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        # Hand-edited values must not stop phone access from starting (or start it by accident).
        merged["remote_access"] = merged["remote_access"] is True
        merged["remote_tailscale_only"] = merged["remote_tailscale_only"] is True
        merged["remote_port"] = valid_port(merged["remote_port"]) or DEFAULT_SETTINGS["remote_port"]
        merged["update_check"] = merged["update_check"] is not False
        try:
            merged["valor_url"] = normalize_valor_url(merged["valor_url"])
        except ValueError:
            merged["valor_url"] = ""  # auto-buy is off
        return merged

    # -- per-task monitor state --------------------------------------------------
    def _state_path(self, task_id: str) -> Path:
        if not _SAFE_ID.match(task_id):
            raise ValueError("bad task id")
        return self.state_dir / f"{task_id}.json"

    def load_state(self, task_id: str) -> dict:
        """Raises OSError if the file exists but can't be read."""
        data = read_json(self._state_path(task_id), {})
        return data if isinstance(data, dict) else {}

    def save_state(self, task_id: str, state: dict) -> None:
        write_json(self._state_path(task_id), state)

    def delete_state(self, task_id: str) -> None:
        _remove(self._state_path(task_id))


def _remove(path: Path) -> None:
    """Delete a file if it exists, retrying briefly while Windows antivirus holds it."""
    for attempt in range(6):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))
