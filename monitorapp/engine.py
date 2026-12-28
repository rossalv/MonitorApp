"""Task engine: owns tasks, proxy lists and settings, and runs each task's
monitor on its own thread with backoff, proxy rotation and Discord delivery."""

from __future__ import annotations

import concurrent.futures
import copy
import logging
import random
import sys
import threading
import time
import traceback
from typing import Any

from .autobuy import AutoBuyer, LockFileError, normalize_valor_url, outcome_alert
from .discord import Delivery, DiscordNotifier, build_payload, is_discord_webhook
from .events import EventBus
from .http import (IMPERSONATE_CHOICES, INSTALL_CURL_CFFI, HttpClient, HttpError, NetworkError, RateLimited,
                   HAVE_CURL_CFFI)
from .monitors import Alert, BaseMonitor, BuyItem, MonitorContext, MonitorError, StopRequested, load_plugins
from .proxies import ProxyRotator, parse_proxy, parse_proxy_list
from .storage import DEFAULT_SETTINGS, Storage
from .util import clamp, new_id, now_ms, truncate, valid_port

log = logging.getLogger("monitorapp.engine")

MAX_DELAY_MS = 3_600_000
STATE_SAVE_EVERY_S = 5.0
PREV_RUNNER_WAIT_S = 60.0  # how long a new runner waits for the one it replaces
OUTBOX_MAX_AGE_MS = 3_600_000  # Discord alerts left unsent at quit are sent on the next start if younger


class ApiError(Exception):
    """A user-facing error: shown in the UI as-is."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# The on/off settings, as the Settings page names them (for error messages).
SWITCH_NAMES = {
    "resume_on_launch": "Resume running tasks on launch",
    "sound": "Alert sound",
    "desktop_notifications": "Desktop notifications",
    "remote_access": "Phone access",
    "remote_tailscale_only": "Tailscale only",
    "update_check": "Check for updates automatically",
}


def switch_value(key: str, value: Any) -> bool:
    """An on/off setting from a request: JSON true/false (or 1/0), anything else is a 400.
    bool() would read the string "false" as on. server.py's PC-only check uses this too,
    so a value can't pass that check as one thing and be saved as another."""
    if value is True or value is False:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ApiError(f"{SWITCH_NAMES.get(key, key)} must be true or false")


def _backoff(failures: int, delay_s: float) -> float:
    base = max(delay_s, 2.0)
    return min(120.0, base * (2 ** max(0, failures - 1)))


def _snapshot(value: Any) -> Any:
    """Copy a monitor's state while its thread may be changing it. Each dict and list
    is copied in one step, which another thread can't interrupt halfway, unlike
    iterating over it to write JSON ("dictionary changed size during iteration")."""
    if isinstance(value, dict):
        return {k: _snapshot(v) for k, v in value.copy().items()}
    if isinstance(value, list):
        return [_snapshot(v) for v in value.copy()]
    return value


class TaskRunner(threading.Thread):
    """Runs one task's monitor. A restart (new name, delay, proxies, Stop then Start...)
    starts a new runner that first waits for the old one, which saves the task's state
    for it and still sends the alerts it finds while stopping.

    Each runner belongs to one *state generation* of its task. Wiping the state (new
    settings, a reset, deleting the task) starts a new generation, and so does a new
    runner that gives up waiting for a stuck old one. A runner of an older generation
    may neither save the state nor send alerts: what it knows is being thrown away."""

    def __init__(self, engine: "Engine", task: dict, prev: "TaskRunner | None" = None):
        super().__init__(name=f"task-{task['id']}", daemon=True)
        self.engine = engine
        self.task = copy.deepcopy(task)
        self.task_id = task["id"]
        self.prev = prev
        self.stop_event = threading.Event()
        self.state_gen = engine._state_gen.get(self.task_id, 0)
        self.state: dict | None = None  # the monitor's state, once loaded
        self._dirty = False
        self._alerted = False  # the current check sent an alert: save the state right after it
        self._last_save = 0.0

    def stop(self) -> None:
        self.stop_event.set()

    @property
    def owns_state(self) -> bool:
        return self.engine._state_gen.get(self.task_id, 0) == self.state_gen

    # -- callbacks handed to the monitor -----------------------------------------
    def _log(self, level: str, msg: str) -> None:
        self.engine._task_log(self.task_id, level, msg)

    def _mark_dirty(self) -> None:
        self._dirty = True

    def save_state(self, force: bool = False) -> None:
        """Write the state if it changed, at most every few seconds unless ``force``."""
        if self.state is None or not (self._dirty or force):
            return
        if not force and time.monotonic() - self._last_save < STATE_SAVE_EVERY_S:
            return
        try:
            with self.engine._state_lock:  # so a wipe can't happen between the check and the write
                if not self.owns_state:
                    return
                # At quit the monitor's own thread may still be changing the state.
                state = self.state if threading.current_thread() is self else _snapshot(self.state)
                self.engine.storage.save_state(self.task_id, state)
                self.engine._stale_state.discard(self.task_id)  # the file is this generation's now
            self._dirty = False
            self._last_save = time.monotonic()
        except Exception as exc:
            self._log("warning", f"Could not save monitor state: {exc}")

    # -- main loop -------------------------------------------------------------------
    def run(self) -> None:  # noqa: C901 - the loop is clearer in one place
        eng = self.engine
        prev = self.prev
        if prev is not None:
            if prev.is_alive():
                prev.join(timeout=PREV_RUNNER_WAIT_S)  # it saves the state this runner is about to load
            eng._take_over_state(self, prev)  # if it is stuck in a request, or gave up on a stuck one
        self.prev = None
        if self.stop_event.is_set():
            eng._set_runtime(self.task_id, status="idle", runner=self)
            return

        task = self.task
        cls = eng.monitors.get(task["type"])
        if cls is None:
            eng._set_runtime(self.task_id, status="error", last_error=f"Unknown store type '{task['type']}'",
                             runner=self)
            self._log("error", f"Unknown store type '{task['type']}': is its plugin file missing?")
            return

        settings = eng.get_settings()
        proxy_lines = eng._proxy_lines(task.get("proxy_list_id"))
        rotator = ProxyRotator(proxy_lines)
        http = HttpClient(rotator=rotator, prefer=settings["http_client"], impersonate=settings["impersonate"],
                          timeout=float(settings["request_timeout_s"]), log=self._log)
        try:
            with eng._state_lock:
                stale = self.task_id in eng._stale_state and not eng._delete_stale_state(self.task_id)
            state = {} if stale else eng.storage.load_state(self.task_id)
        except OSError as exc:  # held by another program for longer than read_json waits
            self._log("warning", f"Could not read what this task saw before ({exc}); it will re-baseline")
            state = {}
        self.state = state
        ctx = MonitorContext(
            task_id=self.task_id, task_name=task["name"], config=task["config"], state=state, http=http,
            stop_event=self.stop_event, _log=self._log, _alert=lambda a: eng._on_alert(self, a),
            _auto_buy=lambda item: eng._on_auto_buy(self, item),
            _mark_dirty=self._mark_dirty,
            _set_status=lambda text: eng._set_runtime(self.task_id, status_text=truncate(str(text), 120),
                                                      runner=self),
        )
        delay_s = task["delay_ms"] / 1000.0
        via = f"{len(rotator)} proxies" if rotator else "no proxies"
        eng._set_runtime(self.task_id, status="starting", started_at=now_ms(), runner=self)
        self._log("info", f"Starting · {http.backend} · {via} · every {delay_s:g}s")

        monitor: BaseMonitor | None = None
        setup_done = False
        failures = 0
        rate_limits = 0  # 429s since the last good check, counted apart from other errors
        last_err = ""
        try:
            monitor = cls(ctx)
            while not self.stop_event.is_set():
                t0 = time.monotonic()
                wait = delay_s
                try:
                    # setup() runs inside the retry loop so a store hiccup at start
                    # (e.g. a timeout) backs off and retries instead of killing the task.
                    if not setup_done:
                        monitor.setup()
                        setup_done = True
                    monitor.check()
                    if failures:
                        self._log("info", f"Recovered after {failures} failed check(s)")
                    failures, rate_limits, last_err = 0, 0, ""
                    eng._set_runtime(self.task_id, status="running", last_check=now_ms(),
                                     latency_ms=int((time.monotonic() - t0) * 1000), inc_checks=True,
                                     runner=self)
                except StopRequested:
                    break
                except (RateLimited, HttpError, NetworkError, MonitorError) as exc:
                    failures += 1
                    level = "warning" if failures < 3 else "error"
                    if isinstance(exc, RateLimited):
                        rate_limits += 1
                        if len(rotator) > 1:
                            wait = max(delay_s, 1.0)
                            msg = f"{exc} · rotating proxy"
                        else:
                            # The store has throttled us: wait 30 s after the first 429, then
                            # double for each one after it (max 120 s), never less than it asks.
                            wait = max(exc.retry_after or 0, _backoff(failures, delay_s),
                                       min(120.0, 30.0 * 2 ** (rate_limits - 1)))
                            msg = f"{exc} · waiting {wait:.0f}s"
                    else:
                        wait = _backoff(failures, delay_s) if len(rotator) <= 1 else max(delay_s, 1.0)
                        msg = f"{exc} · retrying in {wait:.0f}s"
                    self._report_failure(exc, msg, level, failures, last_err)
                    last_err = str(exc)
                except Exception as exc:  # a bug in a monitor: keep going, but say so
                    failures += 1
                    wait = _backoff(failures, delay_s)
                    tb = traceback.extract_tb(exc.__traceback__)
                    where = f" ({tb[-1].name}:{tb[-1].lineno})" if tb else ""
                    log.exception("Task %s check failed", self.task_id)
                    self._report_failure(exc, f"{type(exc).__name__}: {exc}{where} · retrying in {wait:.0f}s",
                                         "error", failures, last_err)
                    last_err = str(exc)
                self.save_state(force=self._alerted)  # an alert went out: never re-send it after a crash
                self._alerted = False
                if self.stop_event.wait(wait * random.uniform(0.9, 1.1)):
                    break
        except StopRequested:
            pass
        except Exception as exc:
            log.exception("Task %s could not start", self.task_id)
            self._log("error", f"Could not start: {type(exc).__name__}: {exc}")
            eng._set_runtime(self.task_id, status="error", last_error=str(exc), runner=self)
            self.stop_event.set()
            eng._task_crashed(self)
        finally:
            if monitor is not None and setup_done:
                try:
                    monitor.teardown()
                except Exception:
                    log.exception("teardown failed")
            self.save_state(force=True)
            http.close()
            eng._runner_finished(self)

    def _report_failure(self, exc: Exception, msg: str, level: str, failures: int, last_err: str) -> None:
        eng = self.engine
        status = "error" if failures >= 3 else None
        eng._set_runtime(self.task_id, last_error=str(exc), last_error_at=now_ms(), inc_errors=True,
                         runner=self, **({"status": status} if status else {}))
        # Do not flood the log with the same error every few seconds.
        if str(exc) != last_err or failures in (1, 3) or failures % 10 == 0:
            self._log(level, msg)


class Engine:
    def __init__(self, storage: Storage, bus: EventBus | None = None):
        self.storage = storage
        self.bus = bus or EventBus()
        self.monitors = load_plugins()
        self._lock = threading.RLock()
        self.settings = storage.load_settings()
        raw_tasks = storage.load("tasks", [])
        self.tasks: dict[str, dict] = {}
        for t in raw_tasks if isinstance(raw_tasks, list) else []:
            if isinstance(t, dict) and t.get("id") and t.get("type"):
                t.setdefault("config", {})
                t.setdefault("delay_ms", 5000)
                t.setdefault("proxy_list_id", None)
                t.setdefault("webhook_url", "")
                t.setdefault("running", False)
                t.setdefault("name", t["type"])
                t.setdefault("created_at", now_ms())
                self.tasks[t["id"]] = t
        raw_proxies = storage.load("proxies", [])
        self.proxy_lists: dict[str, dict] = {
            p["id"]: p for p in (raw_proxies if isinstance(raw_proxies, list) else [])
            if isinstance(p, dict) and p.get("id")
        }
        saved_alerts = storage.load("alerts", [])
        saved_alerts = [a for a in (saved_alerts if isinstance(saved_alerts, list) else []) if isinstance(a, dict)]
        for alert in saved_alerts:
            alert.setdefault("discord", "off")  # saved before delivery was tracked
            alert.setdefault("discord_error", "")
        self.bus.restore_alerts(saved_alerts)
        self.runtime: dict[str, dict] = {tid: self._fresh_runtime() for tid in self.tasks}
        self.runners: dict[str, TaskRunner] = {}
        self._state_lock = threading.Lock()
        self._state_gen: dict[str, int] = {}  # see TaskRunner
        self._stale_state: set[str] = set()  # wiped, but the file could not be deleted: never load it
        self.discord_health: dict = {"ok": None, "error": "", "ts": None}
        self.notifier = DiscordNotifier(log=lambda level, msg: self.bus.log(level, msg),
                                        on_result=self._on_discord_result)
        self._dirty_tasks: set[str] = set()
        self._alerts_dirty = False
        self._warned_no_webhook: set[str] = set()
        self._closing = False
        self.auto_buyer = AutoBuyer(storage.dir / "autobuy.json",
                                    get_address=lambda: self.get_settings()["valor_url"],
                                    log=self._auto_buy_log, announce=self._announce_auto_buy,
                                    on_change=lambda status: self.bus.publish("auto_buy", status))
        self._ticker = threading.Thread(target=self._tick, name="engine-ticker", daemon=True)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._ticker.start()
        backend = "curl_cffi" if HAVE_CURL_CFFI and self.settings["http_client"] != "urllib" else "urllib"
        self.bus.log("info", f"MonitorApp ready · {len(self.monitors)} store types · HTTP: {backend}")
        for name, backup in self.storage.set_aside:
            self.bus.log("warning", f"{name} could not be read and was moved to {backup}; "
                                    "your previous data is in that file")
        if not HAVE_CURL_CFFI:
            self.bus.log("warning", "curl_cffi is not installed. Stores like Shopify block plain Python much "
                                    f"more often. Install it: {INSTALL_CURL_CFFI}")
        self._resend_outbox()
        self.auto_buyer.recover()  # before any task runs: quick tasks a crash cut off
        if self.settings.get("resume_on_launch"):
            resumed = [tid for tid, t in self.tasks.items() if t.get("running")]
            for tid in resumed:
                self._spawn(tid)
            if resumed:
                self.bus.log("info", f"Resumed {len(resumed)} task(s) from last session")
        else:
            for t in self.tasks.values():
                t["running"] = False
            self._save_tasks()

    def shutdown(self, timeout: float = 5.0, discord_timeout: float = 5.0) -> None:
        """Stop every task (waiting up to ``timeout`` s), send queued Discord alerts
        (up to ``discord_timeout`` s; the rest go to outbox.json for the next start)
        and save everything."""
        self._closing = True
        with self._lock:
            runners = list(self.runners.values())
        for r in runners:
            r.stop()
        deadline = time.monotonic() + timeout
        for r in runners:
            r.join(max(0.1, deadline - time.monotonic()))
        for r in runners:
            # A runner still waiting for a stuck one it replaces has no state yet: the
            # stuck one has it. Only the one that owns the state can save it.
            node: TaskRunner | None = r
            while node is not None:
                if node.is_alive():  # stuck in a request: keep what it has seen so far
                    node.save_state(force=True)
                node = node.prev
        # A quick task in flight may still get its answer; otherwise it is "unknown" next time.
        self.auto_buyer.close(max(0.5, deadline - time.monotonic()))
        unsent = self.notifier.flush(discord_timeout)
        if unsent:
            try:
                self.storage.save("outbox", unsent)
                log.warning("%d Discord alert(s) not sent yet; they will be sent on the next start", len(unsent))
            except Exception:
                log.exception("Could not save the unsent Discord alerts")
        with self._state_lock:
            for tid in list(self._stale_state):
                self._delete_stale_state(tid)  # so the next start doesn't load it either
        self._flush(force=True)

    def _resend_outbox(self) -> None:
        """Send the Discord alerts left unsent when the app last quit (if under an hour
        old). Alerts that never made it are marked as failed."""
        try:
            outbox = self.storage.load("outbox", [])
            if outbox:
                self.storage.delete("outbox")
        except OSError as exc:
            self.bus.log("warning", f"Could not read the Discord alerts left unsent last time: {exc}")
            return
        resent = 0
        queued: set = set()
        for item in outbox if isinstance(outbox, list) else []:
            if not (isinstance(item, dict) and isinstance(item.get("url"), str)
                    and isinstance(item.get("payload"), dict) and isinstance(item.get("meta"), dict)):
                continue
            created = item.get("created") if isinstance(item.get("created"), int) else 0
            if now_ms() - created < OUTBOX_MAX_AGE_MS:
                self.notifier.send(item["url"], item["payload"], label=str(item.get("label") or ""),
                                   meta=item["meta"], created=created)
                queued.add(item["meta"].get("alert_id"))
                resent += 1
        stale = 0
        for entry in list(self.bus.alerts):
            if entry.get("discord") in ("queued", "retrying") and entry.get("id") not in queued:
                self.bus.update_alert(entry.get("id"), discord="failed",
                                      discord_error="MonitorApp was closed before it could be sent")
                stale += 1
        if stale:
            self._alerts_dirty = True
            self.bus.log("warning", f"{stale} Discord alert(s) from last time were never sent "
                                    "(MonitorApp was closed first)")
        if resent:
            self.bus.log("info", f"Sending {resent} Discord alert(s) left over from last time")

    def _tick(self) -> None:
        last_alert_save = 0.0
        while True:
            time.sleep(0.5)
            try:
                self._flush()
                if self._alerts_dirty and time.monotonic() - last_alert_save > 3:
                    self._save_alerts()
                    last_alert_save = time.monotonic()
            except Exception:
                log.exception("ticker failed")

    def _flush(self, force: bool = False) -> None:
        with self._lock:
            dirty, self._dirty_tasks = self._dirty_tasks, set()
            views = [self._view(tid) for tid in dirty if tid in self.tasks]
        if views:
            self.bus.publish("tasks", views)
        if force and self._alerts_dirty:
            self._save_alerts()

    def _save_alerts(self) -> None:
        self._alerts_dirty = False
        try:
            self.storage.save("alerts", list(self.bus.alerts))
        except Exception:
            self._alerts_dirty = True  # try again on the next tick
            raise

    # ------------------------------------------------------------------ settings
    def get_settings(self) -> dict:
        with self._lock:
            return dict(self.settings)

    def update_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ApiError("Expected a JSON object")
        with self._lock:
            new = dict(self.settings)
            for key, value in patch.items():
                if key not in DEFAULT_SETTINGS:
                    continue
                default = DEFAULT_SETTINGS[key]
                if isinstance(default, bool):
                    new[key] = switch_value(key, value)
                elif key == "default_delay_ms":
                    new[key] = int(clamp(value, 250, MAX_DELAY_MS, default))
                elif key == "request_timeout_s":
                    new[key] = int(clamp(value, 3, 120, default))
                elif key == "http_client":
                    new[key] = value if value in ("auto", "curl_cffi", "urllib") else default
                elif key == "impersonate":
                    new[key] = value if value in IMPERSONATE_CHOICES else default
                elif key == "theme":
                    new[key] = value if value in ("system", "dark", "light") else default
                elif key == "remote_port":
                    port = valid_port(value)
                    if port is None:
                        raise ApiError("The phone access port must be a number from 1024 to 65535")
                    new[key] = port
                elif key == "valor_url":
                    try:
                        new[key] = normalize_valor_url(value)
                    except ValueError as exc:
                        raise ApiError(str(exc)) from None
                else:
                    new[key] = str(value or "").strip()
            if new["webhook_url"] and not new["webhook_url"].startswith(("http://", "https://")):
                raise ApiError("The webhook URL should start with https://discord.com/api/webhooks/")
            changed_http = any(new[k] != self.settings[k] for k in ("http_client", "impersonate",
                                                                     "request_timeout_s"))
            changed_webhook = new["webhook_url"] != self.settings["webhook_url"]
            self.settings = new
            self.storage.save("settings", new)
        if changed_webhook:
            self._set_discord_health(None, "")
        if changed_http:
            self._restart_running(lambda t: True, reason="HTTP settings changed")
        self.bus.publish("settings", self.get_settings())
        return self.get_settings()

    def get_discord_health(self) -> dict:
        with self._lock:
            return dict(self.discord_health)

    def _set_discord_health(self, ok: bool | None, error: str) -> None:
        """``ok``: None = nothing sent to the current webhook yet, True = the last
        delivery worked, False = an alert could not be delivered (``error`` says why)."""
        with self._lock:
            if (self.discord_health["ok"], self.discord_health["error"]) == (ok, error):
                return
            self.discord_health = {"ok": ok, "error": error, "ts": None if ok is None else now_ms()}
            health = dict(self.discord_health)
        self.bus.publish("discord_health", health)

    # ------------------------------------------------------------------ meta
    def meta(self) -> dict:
        types = sorted((cls.meta() for cls in self.monitors.values()), key=lambda m: (m["order"], m["name"]))
        return {
            "monitor_types": types,
            "http_backends": {"curl_cffi": HAVE_CURL_CFFI, "urllib": True},
            "impersonate_choices": list(IMPERSONATE_CHOICES),
            "in_venv": sys.prefix != sys.base_prefix,
            "install_curl_cffi": INSTALL_CURL_CFFI,
        }

    # ------------------------------------------------------------------ tasks
    @staticmethod
    def _fresh_runtime() -> dict:
        return {"status": "idle", "status_text": "", "checks": 0, "alerts": 0, "errors": 0,
                "discord_failures": 0, "last_check": None, "last_error": "", "last_error_at": None,
                "latency_ms": None, "started_at": None}

    def _view(self, tid: str) -> dict:
        t = self.tasks[tid]
        rt = self.runtime.setdefault(tid, self._fresh_runtime())
        cls = self.monitors.get(t["type"])
        plist = self.proxy_lists.get(t.get("proxy_list_id") or "")
        return {
            "id": tid,
            "type": t["type"],
            "type_name": cls.name if cls else t["type"],
            "color": cls.color if cls else "#888888",
            "icon": cls.icon if cls else "store",
            "name": t["name"],
            "target": cls.target_label(t["config"]) if cls else "",
            "config": t["config"],
            "delay_ms": t["delay_ms"],
            "proxy_list_id": t.get("proxy_list_id"),
            "proxy_list_name": plist["name"] if plist else "",
            "proxy_count": len(plist["proxies"]) if plist else 0,
            "webhook_url": t.get("webhook_url", ""),
            "running": bool(t.get("running")),
            "created_at": t.get("created_at"),
            **rt,
        }

    def list_tasks(self) -> list[dict]:
        with self._lock:
            return [self._view(tid) for tid in self.tasks]

    def get_task(self, tid: str) -> dict:
        with self._lock:
            if tid not in self.tasks:
                raise ApiError("Task not found", 404)
            return self._view(tid)

    def _clean_task_input(self, payload: dict, existing: dict | None = None) -> dict:
        if not isinstance(payload, dict):
            raise ApiError("Expected a JSON object")
        ttype = existing["type"] if existing else payload.get("type")
        cls = self.monitors.get(ttype or "")
        if cls is None:
            raise ApiError(f"Unknown store type '{ttype}'")
        raw_config = payload.get("config", existing["config"] if existing else {})
        if not isinstance(raw_config, dict):
            raise ApiError("config must be an object")
        try:
            config = cls.validate(raw_config)
        except ValueError as exc:
            raise ApiError(str(exc)) from None
        delay_default = existing["delay_ms"] if existing else cls.default_delay_ms
        delay = int(clamp(payload.get("delay_ms", delay_default), cls.min_delay_ms, MAX_DELAY_MS, delay_default))
        proxy_list_id = payload.get("proxy_list_id", existing.get("proxy_list_id") if existing else None) or None
        if proxy_list_id and proxy_list_id not in self.proxy_lists:
            raise ApiError("That proxy list no longer exists")
        if not cls.supports_proxies:
            proxy_list_id = None
        webhook = str(payload.get("webhook_url", existing.get("webhook_url", "") if existing else "") or "").strip()
        if webhook and not webhook.startswith(("http://", "https://")):
            raise ApiError("The task's webhook URL should start with https://discord.com/api/webhooks/")
        name = str(payload.get("name") or "").strip()
        if not name and existing and "name" not in payload:
            name = existing["name"]
        if existing and name == existing["name"] == truncate(cls.default_task_name(existing["config"]), 80):
            name = ""  # still the automatic name: follow the new store/URL
        if not name:
            name = cls.default_task_name(config)
        return {"type": cls.type_id, "name": truncate(name, 80), "config": config, "delay_ms": delay,
                "proxy_list_id": proxy_list_id, "webhook_url": webhook}

    def _prepare_config(self, cls: type[BaseMonitor], config: Any, proxy_list_id: Any) -> Any:
        """The store type's lookup before a task is saved (``BaseMonitor.prepare``). It may
        ask the store something, so never call this while holding the engine lock."""
        if not isinstance(config, dict) or cls.prepare.__func__ is BaseMonitor.prepare.__func__:
            return config  # the caller rejects one that isn't an object
        settings = self.get_settings()
        http = HttpClient(rotator=ProxyRotator(self._proxy_lines(proxy_list_id)), prefer=settings["http_client"],
                          impersonate=settings["impersonate"], timeout=min(15.0, float(settings["request_timeout_s"])))
        try:
            return cls.prepare(config, http)
        except ValueError as exc:
            raise ApiError(str(exc)) from None
        finally:
            http.close()

    def create_tasks(self, payload: dict) -> list[dict]:
        """Create one task, or several when a multi-line field (e.g. a list of store
        URLs, one per line) is filled in. ``start: true`` starts them right away."""
        if not isinstance(payload, dict):
            raise ApiError("Expected a JSON object")
        cls = self.monitors.get(payload.get("type") or "")
        if cls is None:
            raise ApiError(f"Unknown store type '{payload.get('type')}'")
        config = payload.get("config") or {}
        if not isinstance(config, dict):
            raise ApiError("config must be an object")
        variants = [config]
        for f in cls.fields:
            if f.multi and isinstance(config.get(f.key), str):
                lines = [ln.strip() for ln in config[f.key].splitlines() if ln.strip()]
                if len(lines) > 1:
                    if len(lines) > 200:
                        raise ApiError("That's more than 200 lines: add them in smaller batches")
                    variants = [{**config, f.key: ln} for ln in lines]
                break
        cleaned = []
        for i, cfg in enumerate(variants):
            p = {**payload, "config": cfg}
            if len(variants) > 1:
                p["name"] = ""  # each gets its own name from its target
            try:
                p["config"] = self._prepare_config(cls, cfg, payload.get("proxy_list_id"))
                cleaned.append(self._clean_task_input(p))
            except ApiError as exc:
                prefix = f"Line {i + 1}: " if len(variants) > 1 else ""
                raise ApiError(prefix + str(exc)) from None
        created = []
        with self._lock:
            for c in cleaned:
                tid = new_id("t")
                self.tasks[tid] = {"id": tid, **c, "running": False, "created_at": now_ms()}
                self.runtime[tid] = self._fresh_runtime()
                created.append(tid)
            self._save_tasks()
        for tid in created:
            self.bus.log("info", f"Added task “{self.tasks[tid]['name']}”", task_id=tid,
                         task_name=self.tasks[tid]["name"])
        if payload.get("start"):
            for tid in created:
                self.start_task(tid)
        with self._lock:
            views = [self._view(tid) for tid in created]
        self.bus.publish("tasks", views)
        return views

    def update_task(self, tid: str, payload: dict) -> dict:
        if isinstance(payload, dict) and "config" in payload:
            with self._lock:
                task = dict(self.tasks.get(tid) or {})
            cls = self.monitors.get(task.get("type") or "")
            if cls is not None:
                proxies = payload.get("proxy_list_id", task.get("proxy_list_id"))
                payload = {**payload, "config": self._prepare_config(cls, payload["config"], proxies)}
        with self._lock:
            existing = self.tasks.get(tid)
            if existing is None:
                raise ApiError("Task not found", 404)
            cleaned = self._clean_task_input(payload, existing)
            config_changed = cleaned["config"] != existing["config"]
            runtime_changed = config_changed or any(
                cleaned[k] != existing.get(k) for k in ("delay_ms", "proxy_list_id", "webhook_url", "name"))
            existing.update(cleaned)
            self._save_tasks()
            was_running = existing.get("running")
            old = self.runners.get(tid)
            if config_changed:
                self._wipe_state(tid)  # before stop(): the stopping runner must not save it back
                if old is not None:
                    old.stop()
                rt = self.runtime[tid]
                rt.update(checks=0, alerts=0, errors=0, discord_failures=0, last_error="", status_text="")
        if was_running and runtime_changed:
            self._spawn(tid, restart=True)
        self._mark(tid)
        return self.get_task(tid)

    def delete_tasks(self, ids: list[str]) -> None:
        with self._lock:
            for tid in ids:
                if tid not in self.tasks:
                    continue
                self._wipe_state(tid)
                runner = self.runners.pop(tid, None)
                if runner is not None:
                    runner.stop()
                del self.tasks[tid]
                self.runtime.pop(tid, None)
                self._dirty_tasks.discard(tid)
            self._save_tasks()
        self.bus.publish("tasks_removed", list(ids))

    def duplicate_task(self, tid: str) -> dict:
        with self._lock:
            t = self.tasks.get(tid)
            if t is None:
                raise ApiError("Task not found", 404)
            new_tid = new_id("t")
            clone = copy.deepcopy(t)
            clone.update(id=new_tid, name=truncate(f"{t['name']} (copy)", 80), running=False,
                         created_at=now_ms())
            # Insert right after the original so it shows up next to it.
            items = list(self.tasks.items())
            idx = [k for k, _ in items].index(tid) + 1
            items.insert(idx, (new_tid, clone))
            self.tasks = dict(items)
            self.runtime[new_tid] = self._fresh_runtime()
            self._save_tasks()
            view = self._view(new_tid)
        self.bus.publish("tasks_reordered", list(self.tasks))
        self.bus.publish("tasks", [view])
        return view

    def start_task(self, tid: str, *, save: bool = True) -> None:
        with self._lock:
            t = self.tasks.get(tid)
            if t is None:
                raise ApiError("Task not found", 404)
            runner = self.runners.get(tid)
            if t.get("running") and runner is not None and runner.is_alive() and not runner.stop_event.is_set():
                return
            t["running"] = True
            if save:
                self._save_tasks()
        self._spawn(tid)

    def stop_task(self, tid: str, *, save: bool = True) -> None:
        with self._lock:
            t = self.tasks.get(tid)
            if t is None:
                raise ApiError("Task not found", 404)
            t["running"] = False
            if save:
                self._save_tasks()
            runner = self.runners.get(tid)
            if runner is not None:
                runner.stop()
            self.runtime[tid]["status"] = "stopping" if runner is not None and runner.is_alive() else "idle"
            self._mark(tid)

    def reset_state(self, tid: str) -> dict:
        """Forget everything the task has seen: its next check re-baselines silently."""
        with self._lock:
            t = self.tasks.get(tid)
            if t is None:
                raise ApiError("Task not found", 404)
            self._wipe_state(tid)
            runner = self.runners.get(tid)
            if runner is not None:
                runner.stop()
            running = bool(t.get("running"))
        if running:
            self._spawn(tid, restart=True)
        self._task_log(tid, "info", "Forgot what this task has seen: its next check records the store again, "
                                    "without alerts")
        return self.get_task(tid)

    def bulk(self, action: str, ids: list[str] | None) -> dict:
        with self._lock:
            targets = list(self.tasks) if ids is None else [i for i in ids if i in self.tasks]
        if action in ("start", "stop"):
            fn = self.start_task if action == "start" else self.stop_task
            try:
                for tid in targets:
                    try:
                        fn(tid, save=False)
                    except ApiError:
                        pass  # deleted meanwhile
            finally:
                with self._lock:
                    self._save_tasks()  # once, not once per task
        elif action == "delete":
            self.delete_tasks(targets)
        else:
            raise ApiError(f"Unknown action '{action}'")
        return {"ok": True, "count": len(targets)}

    def _spawn(self, tid: str, restart: bool = False) -> None:
        with self._lock:
            if self._closing or tid not in self.tasks:
                return
            t = self.tasks[tid]
            t["running"] = True
            prev = self.runners.get(tid)
            if prev is not None and prev.is_alive():
                if not restart and not prev.stop_event.is_set():
                    return
                prev.stop()
            else:
                prev = None
            runner = TaskRunner(self, t, prev=prev)
            self.runners[tid] = runner
            rt = self.runtime[tid]
            rt.update(status="starting", last_error="")
            self._mark(tid)
            # Start it before releasing the lock: a runner that is in self.runners but not
            # alive yet would look finished to the next start/stop, and be orphaned.
            runner.start()

    def _restart_running(self, predicate, reason: str) -> None:
        with self._lock:
            ids = [tid for tid, t in self.tasks.items() if t.get("running") and predicate(t)]
        for tid in ids:
            self._spawn(tid, restart=True)
        if ids:
            self.bus.log("info", f"Restarted {len(ids)} running task(s): {reason}")

    def _save_tasks(self) -> None:
        self.storage.save("tasks", list(self.tasks.values()))

    def _wipe_state(self, tid: str) -> None:
        """Forget what a task has seen. Runners started before this can no longer save
        its state or send its alerts (see TaskRunner)."""
        with self._state_lock:
            self._state_gen[tid] = self._state_gen.get(tid, 0) + 1
            self._stale_state.add(tid)
            self._delete_stale_state(tid)

    def _delete_stale_state(self, tid: str) -> bool:
        """Delete a wiped state file (the caller holds ``_state_lock``). If it can't be
        deleted (held by antivirus for longer than ``delete_state`` waits), the restart
        or delete still goes ahead: the file is never loaded, and deleting it is tried
        again when a runner of the task starts and at quit, unless a runner of the new
        generation overwrites it first."""
        try:
            self.storage.delete_state(tid)
        except OSError as exc:
            log.warning("Could not delete the state of task %s: %s", tid, exc)
            self.bus.log("warning", f"Could not delete what this task saw before ({exc}); it is ignored",
                         task_id=tid, task_name=self.tasks[tid]["name"] if tid in self.tasks else "")
            return False
        self._stale_state.discard(tid)
        return True

    def _take_over_state(self, runner: TaskRunner, prev: TaskRunner) -> None:
        """``runner`` has waited for ``prev``, the runner it replaces.

        If ``prev`` already took the state over from a stuck runner before it (and was
        then stopped too, by an edit made while it waited), ``runner`` carries on in
        ``prev``'s generation. If ``prev`` itself is still stuck in a request, ``runner``
        starts a new generation: from now on only ``runner`` may save the task's state
        or send its alerts, and nothing before it can."""
        with self._state_lock:
            if prev.state_gen > runner.state_gen and prev.owns_state:
                runner.state_gen = prev.state_gen  # only a takeover raises a runner's generation
            if prev.is_alive() and runner.owns_state:
                runner.state_gen = self._state_gen[runner.task_id] = runner.state_gen + 1

    # ------------------------------------------------------------------ runner callbacks
    def _mark(self, tid: str) -> None:
        with self._lock:
            self._dirty_tasks.add(tid)

    def _is_current(self, runner: TaskRunner) -> bool:
        return self.runners.get(runner.task_id) is runner

    def _set_runtime(self, tid: str, *, runner: TaskRunner | None = None, inc_checks: bool = False,
                     inc_errors: bool = False, **fields: Any) -> None:
        with self._lock:
            if tid not in self.tasks or (runner is not None and not self._is_current(runner)):
                return
            rt = self.runtime.setdefault(tid, self._fresh_runtime())
            if runner is not None and runner.stop_event.is_set() and fields.get("status") in ("running", "starting"):
                fields.pop("status")
            rt.update(fields)
            if inc_checks:
                rt["checks"] += 1
            if inc_errors:
                rt["errors"] += 1
            self._dirty_tasks.add(tid)

    def _runner_finished(self, runner: TaskRunner) -> None:
        with self._lock:
            if self._is_current(runner):
                rt = self.runtime.get(runner.task_id)
                if rt is not None and rt["status"] != "error":
                    rt["status"] = "idle"
                if rt is not None:
                    rt["status_text"] = ""
                self.runners.pop(runner.task_id, None)
                self._dirty_tasks.add(runner.task_id)
        self.bus.log("info", "Stopped", task_id=runner.task_id, task_name=runner.task.get("name", ""))

    def _task_crashed(self, runner: TaskRunner) -> None:
        with self._lock:
            t = self.tasks.get(runner.task_id)
            if t is not None and self._is_current(runner):
                t["running"] = False
                self._save_tasks()

    def _task_log(self, tid: str, level: str, msg: str) -> None:
        t = self.tasks.get(tid)
        self.bus.log(level, msg, task_id=tid, task_name=t["name"] if t else "")

    def _on_alert(self, runner: TaskRunner, alert: Alert) -> None:
        if not isinstance(alert, Alert):
            raise TypeError("monitors must report Alert objects")
        tid = runner.task_id
        with self._lock:
            # A runner that is merely being restarted still alerts (its successor loads the
            # state it saves); one whose state is being thrown away does not.
            if not runner.owns_state:
                return
            t = self.tasks.get(tid)
            if t is None:
                return
            runner._alerted = True
            cls = self.monitors.get(t["type"])
            self.runtime[tid]["alerts"] += 1
            self._dirty_tasks.add(tid)
            task_name, webhook = t["name"], t.get("webhook_url") or self.settings["webhook_url"]
            settings = dict(self.settings)
        self._publish_alert(alert, tid=tid, task_name=task_name, ttype=t["type"],
                            type_name=cls.name if cls else t["type"], webhook=webhook, settings=settings)

    def _publish_alert(self, alert: Alert, *, tid: str | None, task_name: str, ttype: str, type_name: str,
                       webhook: str, settings: dict) -> None:
        """Show an alert in Activity and send it to Discord."""
        entry = self.bus.alert({"task_id": tid, "task_name": task_name, "type": ttype, "type_name": type_name,
                                **alert.to_dict(),
                                "discord": "queued" if webhook else "off", "discord_error": ""})
        self._alerts_dirty = True
        self.bus.log("alert", f"{alert.kind_label}: {alert.title}", task_id=tid, task_name=task_name)
        if webhook:
            payload = build_payload(alert, task_name=task_name, username=settings["webhook_username"],
                                    avatar_url=settings["webhook_avatar_url"],
                                    content=alert.content or settings["webhook_content"])
            self.notifier.send(webhook, payload, label=task_name, meta={"alert_id": entry["id"], "task_id": tid})
        elif tid not in self._warned_no_webhook:
            self._warned_no_webhook.add(tid)
            self.bus.log("warning", "No Discord webhook set: alerts only show in Activity. "
                                    "Add one in Settings.", task_id=tid, task_name=task_name)

    # ------------------------------------------------------------------ auto-buy once (autobuy.py)
    def _on_auto_buy(self, runner: TaskRunner, item: BuyItem) -> None:
        """A task's chosen item came in stock (after its stock alert went out). The rest
        happens on a thread of its own, so a slow Valor holds up neither checks nor alerts."""
        tid = runner.task_id
        with self._lock:
            t = self.tasks.get(tid)
            if t is None or not self._may_buy(runner):
                return
            cls = self.monitors.get(t["type"])
            context = {"tid": tid, "task_name": t["name"], "ttype": t["type"],
                       "type_name": cls.name if cls else t["type"], "webhook": t.get("webhook_url") or ""}
        self.auto_buyer.trigger(item, still_wanted=lambda: self._may_buy(runner), context=context)

    def _may_buy(self, runner: TaskRunner) -> bool:
        """Whether a detection still counts: not while quitting, not from a stopped or deleted
        task, and not from a runner whose state is being thrown away (new settings, a reset).
        One that is only being restarted counts, as it does for alerts."""
        with self._lock:
            t = self.tasks.get(runner.task_id)
            return bool(t and t.get("running") and runner.owns_state and not self._closing)

    def _auto_buy_log(self, level: str, msg: str, context: dict | None) -> None:
        context = context or {}
        self.bus.log(level, msg, task_id=context.get("tid"), task_name=context.get("task_name", ""))

    def _announce_auto_buy(self, entry: dict, context: dict | None) -> None:
        """How a purchase went, in Activity and Discord. ``context`` is None for one that a
        crash cut off (its task may be gone)."""
        alert = outcome_alert(entry)
        settings = self.get_settings()
        context = context or {"tid": None, "task_name": "Auto-buy", "ttype": "shopify", "type_name": "Shopify",
                              "webhook": ""}
        self._auto_buy_log("info" if entry["outcome"] == "accepted" else "error",
                           alert.description.replace("\n", " "), context)
        self._publish_alert(alert, settings=settings,
                            **{**context, "webhook": context["webhook"] or settings["webhook_url"]})

    def reset_auto_buy(self, payload: dict) -> dict:
        """"Allow another buy": lift the lock the user was looking at (``key`` and ``ts``)."""
        if not isinstance(payload, dict):
            raise ApiError("Expected a JSON object")
        try:
            entry = self.auto_buyer.reset(payload.get("key"), payload.get("ts"))
        except (LookupError, LockFileError) as exc:
            raise ApiError(str(exc.args[0]), 409) from None
        except OSError as exc:
            raise ApiError(f"Could not save that ({exc.strerror or exc}). The item stays locked.", 500) from None
        name = " – ".join(x for x in (entry.get("title"), entry.get("size")) if x) or entry["key"]
        self.bus.log("info", f"Auto-buy may buy “{name}” once more, the next time it comes in stock")
        return self.auto_buyer.status()

    def _on_discord_result(self, delivery: Delivery, status: str, error: str) -> None:
        """Called by the notifier's thread for every outcome of an alert's delivery."""
        tid = delivery.meta.get("task_id")
        entry = self.bus.update_alert(delivery.meta.get("alert_id"), discord=status, discord_error=error)
        if entry is not None:
            self._alerts_dirty = True
        what = f"“{entry['title']}”" if entry and entry.get("title") else "an alert"
        if status == "sent":
            self._set_discord_health(True, "")
        elif status == "retrying" and delivery.failures == 1:
            self._task_log(tid, "warning", f"Discord did not take {what} ({error}); "
                                           "retrying for up to an hour")
        elif status == "failed":
            with self._lock:
                rt = self.runtime.get(tid)
                if rt is not None:
                    rt["discord_failures"] += 1
                    self._dirty_tasks.add(tid)
            self._task_log(tid, "error", f"Could not send {what} to Discord: {error}")
            self._set_discord_health(False, error)

    # ------------------------------------------------------------------ proxies
    def _proxy_lines(self, list_id: str | None) -> list[str]:
        with self._lock:
            plist = self.proxy_lists.get(list_id or "")
            return list(plist["proxies"]) if plist else []

    def _proxy_view(self, plist: dict) -> dict:
        used_by = sum(1 for t in self.tasks.values() if t.get("proxy_list_id") == plist["id"])
        return {"id": plist["id"], "name": plist["name"], "proxies": plist["proxies"],
                "count": len(plist["proxies"]), "used_by": used_by, "created_at": plist.get("created_at")}

    def list_proxy_lists(self) -> list[dict]:
        with self._lock:
            return [self._proxy_view(p) for p in self.proxy_lists.values()]

    def save_proxy_list(self, payload: dict, list_id: str | None = None) -> dict:
        if not isinstance(payload, dict):
            raise ApiError("Expected a JSON object")
        name = truncate(str(payload.get("name") or "").strip(), 60)
        raw = payload.get("proxies", "")
        good, errors = parse_proxy_list(raw)
        if errors:
            more = f" (+{len(errors) - 3} more)" if len(errors) > 3 else ""
            raise ApiError("Some proxies could not be read: " + "; ".join(errors[:3]) + more)
        with self._lock:
            if list_id is not None:
                plist = self.proxy_lists.get(list_id)
                if plist is None:
                    raise ApiError("Proxy list not found", 404)
                changed = plist["proxies"] != good
                plist.update(name=name or plist["name"], proxies=good)
            else:
                if not good:
                    raise ApiError("Paste at least one proxy")
                list_id = new_id("p")
                plist = {"id": list_id, "name": name or f"Proxy list {len(self.proxy_lists) + 1}",
                         "proxies": good, "created_at": now_ms()}
                self.proxy_lists[list_id] = plist
                changed = False
            self.storage.save("proxies", list(self.proxy_lists.values()))
            view = self._proxy_view(plist)
        if changed:
            self._restart_running(lambda t: t.get("proxy_list_id") == list_id, reason="proxy list updated")
        self.bus.publish("proxies", self.list_proxy_lists())
        return view

    def delete_proxy_list(self, list_id: str) -> None:
        with self._lock:
            if list_id not in self.proxy_lists:
                raise ApiError("Proxy list not found", 404)
            del self.proxy_lists[list_id]
            affected = [tid for tid, t in self.tasks.items() if t.get("proxy_list_id") == list_id]
            for tid in affected:
                self.tasks[tid]["proxy_list_id"] = None
                self._dirty_tasks.add(tid)
            self.storage.save("proxies", list(self.proxy_lists.values()))
            self._save_tasks()
        self._restart_running(lambda t: t["id"] in affected, reason="proxy list deleted, now without proxies")
        self.bus.publish("proxies", self.list_proxy_lists())

    def test_proxies(self, payload: dict) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        url = str(payload.get("url") or "https://www.google.com/generate_204").strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        if payload.get("list_id"):
            lines = self._proxy_lines(payload["list_id"])
        else:
            lines, errors = parse_proxy_list(payload.get("proxies", ""))
            if errors:
                raise ApiError(errors[0])
        if not lines:
            raise ApiError("No proxies to test")
        lines = lines[:200]
        settings = self.get_settings()
        timeout = min(15.0, float(settings["request_timeout_s"]))

        def one(line: str) -> dict:
            proxy = parse_proxy(line)
            client = HttpClient(rotator=ProxyRotator([line]), prefer=settings["http_client"],
                                impersonate=settings["impersonate"], timeout=timeout)
            try:
                resp = client.get(url)
                ok = resp.status < 400
                return {"proxy": proxy.masked, "ok": ok, "status": resp.status, "ms": resp.elapsed_ms,
                        "error": "" if ok else f"HTTP {resp.status}"}
            except NetworkError as exc:
                return {"proxy": proxy.masked, "ok": False, "status": 0, "ms": None, "error": str(exc)[:160]}
            except HttpError as exc:  # e.g. a refused redirect to this computer (RateLimited too)
                return {"proxy": proxy.masked, "ok": False, "status": exc.status, "ms": None,
                        "error": str(exc)[:160]}
            except Exception as exc:  # one odd proxy must not fail the whole test with a 500
                log.exception("Proxy test failed")
                return {"proxy": proxy.masked, "ok": False, "status": 0, "ms": None,
                        "error": f"Test failed: {type(exc).__name__}: {exc}"[:160]}
            finally:
                client.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(one, lines))
        good = sum(1 for r in results if r["ok"])
        return {"url": url, "results": results, "ok": good, "total": len(results)}

    # ------------------------------------------------------------------ alerts / webhook
    def list_alerts(self, limit: int = 200) -> list[dict]:
        return list(self.bus.alerts)[-limit:][::-1]

    def clear_alerts(self) -> None:
        self.bus.alerts.clear()
        self._alerts_dirty = True
        self.bus.publish("alerts_cleared", True)

    def test_webhook(self, payload: dict) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        settings = self.get_settings()
        url = str(payload.get("url") or settings["webhook_url"] or "").strip()
        if not url:
            raise ApiError("Paste your Discord webhook URL first")
        alert = Alert(kind="test", title="MonitorApp is connected ✅",
                      description="Alerts from your monitors will show up in this channel.",
                      store="MonitorApp")
        alert.add_field("Store types", ", ".join(sorted(c.name for c in self.monitors.values())), inline=False)
        body = build_payload(alert, task_name="Webhook test", username=settings["webhook_username"],
                             avatar_url=settings["webhook_avatar_url"], content="")
        ok, msg = self.notifier.send_now(url, body)
        if ok and url == settings["webhook_url"]:
            self._set_discord_health(True, "")
        warning = "" if is_discord_webhook(url) else "This doesn't look like a Discord webhook URL."
        return {"ok": ok, "message": msg, "warning": warning}
