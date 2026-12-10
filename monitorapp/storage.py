"""JSON files under the data folder: settings, tasks, proxy lists, alert history
and each task's monitor state (so a restart does not re-ping old products)."""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any

from .util import read_json, write_json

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
}

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Storage:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.state_dir = self.dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # -- generic -----------------------------------------------------------------
    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def load(self, name: str, default: Any) -> Any:
        with self._lock:
            return read_json(self._path(name), default)

    def save(self, name: str, data: Any) -> None:
        with self._lock:
            write_json(self._path(name), data)

    # -- settings ----------------------------------------------------------------
    def load_settings(self) -> dict:
        data = self.load("settings", {})
        merged = dict(DEFAULT_SETTINGS)
        if isinstance(data, dict):
            merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        return merged

    # -- per-task monitor state --------------------------------------------------
    def _state_path(self, task_id: str) -> Path:
        if not _SAFE_ID.match(task_id):
            raise ValueError("bad task id")
        return self.state_dir / f"{task_id}.json"

    def load_state(self, task_id: str) -> dict:
        data = read_json(self._state_path(task_id), {})
        return data if isinstance(data, dict) else {}

    def save_state(self, task_id: str, state: dict) -> None:
        write_json(self._state_path(task_id), state)

    def delete_state(self, task_id: str) -> None:
        try:
            os.remove(self._state_path(task_id))
        except FileNotFoundError:
            pass
