"""In-process event bus: feeds the live UI (Server-Sent Events) and keeps recent
logs and alerts in memory."""

from __future__ import annotations

import itertools
import logging
import queue
import threading
from collections import deque
from typing import Any

from .util import now_ms

_activity = logging.getLogger("monitorapp.activity")
_LEVELS = {"info": logging.INFO, "alert": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


class EventBus:
    def __init__(self, log_capacity: int = 3000, alert_capacity: int = 300):
        self._subs: set[queue.Queue] = set()
        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        self.logs: deque[dict] = deque(maxlen=log_capacity)
        self.alerts: deque[dict] = deque(maxlen=alert_capacity)

    # -- subscriptions -----------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, event: str, data: Any) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait((event, data))
            except queue.Full:  # a stuck browser tab must not block monitors
                q.dead = True  # type: ignore[attr-defined]  # its SSE loop closes; the UI reconnects
                with self._lock:
                    self._subs.discard(q)

    # -- helpers ---------------------------------------------------------------
    def log(self, level: str, msg: str, *, task_id: str | None = None, task_name: str = "") -> dict:
        entry = {"id": next(self._seq), "ts": now_ms(), "level": level, "msg": msg,
                 "task_id": task_id, "task_name": task_name}
        self.logs.append(entry)
        self.publish("log", entry)
        _activity.log(_LEVELS.get(level, logging.INFO), "%s%s", f"[{task_name}] " if task_name else "", msg)
        return entry

    def alert(self, entry: dict) -> dict:
        entry = dict(entry)
        entry.setdefault("id", next(self._seq))
        entry.setdefault("ts", now_ms())
        self.alerts.append(entry)
        self.publish("alert", entry)
        return entry

    def restore_alerts(self, saved: list[dict]) -> None:
        """Load the saved alert history. New ids continue after the highest saved one,
        so an id never names two alerts."""
        self.alerts.extend(saved)
        top = max((a["id"] for a in self.alerts if isinstance(a.get("id"), int)), default=0)
        self._seq = itertools.count(max(top + 1, next(self._seq)))

    def update_alert(self, alert_id: Any, **changes: Any) -> dict | None:
        """Change fields of a recent alert in place and publish ``alert_updated``
        ({"id", **changes}) if anything changed. Returns the alert, or None if it is
        no longer in the history. Only change keys the alert already has: another
        thread may be serialising it at the same moment."""
        for entry in reversed(list(self.alerts)):  # copy: other threads append
            if entry.get("id") == alert_id:
                if any(entry.get(k) != v for k, v in changes.items()):
                    entry.update(changes)
                    self.publish("alert_updated", {"id": alert_id, **changes})
                return entry
        return None
