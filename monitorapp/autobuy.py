"""Auto-buy once: one quick task to Valor (a checkout bot) the first time a chosen item
comes in stock, then a lock on that item until the user resets it by hand.

A quick task can place a real order, so every doubt here ends in *not* sending:

* The lock is written to ``data/autobuy.json`` and synced to the disk before Valor is
  asked. If that fails, or the file can't be read, nothing is sent.
* One attempt per lock. No retry, no redirect and no proxy, whatever happens; the item
  stays locked for every outcome.
* A crash between the lock and the answer leaves ``sending`` in the file. The next start
  turns that into ``unknown``; it is never sent again.

Locks are kept apart from the tasks and their state (which are wiped by an edit, a reset
or a delete) and are keyed by shop host + variant id, for all tasks together. Outcomes:
``accepted`` (2xx: Valor took the quick task, which is not the same as bought),
``refused`` (any other answer), ``unreachable`` (never connected) and ``unknown``
(connected, but no clear answer).
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple
from urllib.parse import urlsplit

from . import __version__
from .monitors.base import Alert, BuyItem
from .util import fsync_dir, now_ms, write_json

log = logging.getLogger("monitorapp.autobuy")

CONNECT_TIMEOUT_S = 5.0
TOTAL_TIMEOUT_S = 10.0     # from connected to answered, however slowly the bytes come
REPLY_LIMIT = 200          # characters of Valor's answer that are kept
FILE_VERSION = 1
SENDING = "sending"
OUTCOMES = ("accepted", "refused", "unreachable", "unknown")

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*(?::[0-9]{{1,5}})?")
_VARIANT = re.compile(r"[0-9]{1,20}")


# --- the Valor address ------------------------------------------------------------------
def normalize_valor_url(raw: Any) -> str:
    """``http://host:port`` from what the user typed (a whole quick task link is fine), or
    "" for nothing: auto-buy is off. Raises ValueError for anything else."""
    text = str(raw or "").strip()
    if not text:
        return ""
    problem = ValueError("The Valor address must look like http://192.168.1.50:PORT (the computer Valor runs "
                         "on, and the port from its quick task link)")
    if re.search(r"\s", text):
        raise problem
    if "://" not in text:
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        raise problem from None
    if (parts.scheme.lower() != "http" or "@" in parts.netloc or not port or not _HOST.fullmatch(host)
            or parts.path not in ("", "/", "/quickTask")):
        raise problem
    return f"http://{host}:{port}"


# --- the one request -------------------------------------------------------------------------
class Result(NamedTuple):
    outcome: str
    detail: str      # short and plain: "HTTP 500", "connection refused"
    reply: str = ""  # the start of what Valor answered


def quick_task_path(host: str, variant_id: str) -> str:
    """The request path, in the form Valor's own link has: the cart link is not
    percent-encoded, so nothing that would need it may get in here."""
    if not _HOST.fullmatch(host or "") or not _VARIANT.fullmatch(variant_id or ""):
        raise ValueError(f"not a shop host and a variant id: {host!r}, {variant_id!r}")
    return f"/quickTask?url=https://{host}/cart/{variant_id}:1"


def open_connection(host: str, port: int) -> http.client.HTTPConnection:
    """Connect to Valor directly: http.client knows no proxies, redirects or retries."""
    conn = http.client.HTTPConnection(host, port, timeout=CONNECT_TIMEOUT_S)
    conn.connect()
    conn.auto_open = 0  # never connect a second time by itself
    return conn


def send_quick_task(address: str, host: str, variant_id: str) -> Result:
    """Ask Valor once to buy one of this variant. Never raises for what the network or
    Valor does; that is the outcome."""
    path = quick_task_path(host, variant_id)
    parts = urlsplit(address)
    try:
        conn = open_connection(parts.hostname or "", parts.port or 0)
    except OSError as exc:
        return Result("unreachable", _reason(exc))
    sock = conn.sock
    sock.settimeout(TOTAL_TIMEOUT_S)
    # The socket's timeout starts over with every byte; this ends the wait for good.
    timer = threading.Timer(TOTAL_TIMEOUT_S, _hang_up, args=(sock,))
    timer.daemon = True
    timer.start()
    started = time.monotonic()
    try:
        conn.putrequest("GET", path, skip_accept_encoding=True)
        conn.putheader("User-Agent", f"MonitorApp/{__version__}")
        conn.putheader("Connection", "close")
        conn.endheaders()
        resp = conn.getresponse()
        try:
            reply = " ".join(resp.read(4 * REPLY_LIMIT).decode("utf-8", "replace").split())[:REPLY_LIMIT]
        except (OSError, http.client.HTTPException):
            reply = ""  # the status is what counts
        return Result("accepted" if 200 <= resp.status < 300 else "refused", f"HTTP {resp.status}", reply)
    except (OSError, http.client.HTTPException) as exc:
        late = time.monotonic() - started >= TOTAL_TIMEOUT_S * 0.95
        return Result("unknown", f"no answer within {TOTAL_TIMEOUT_S:.0f} seconds" if late else _reason(exc))
    finally:
        timer.cancel()
        conn.close()


def _hang_up(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _reason(exc: Exception) -> str:
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    if isinstance(exc, http.client.RemoteDisconnected):
        return "Valor closed the connection without answering"
    if isinstance(exc, ConnectionError):
        return "the connection was cut off"
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, http.client.HTTPException):
        return "the answer made no sense"
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


# --- the locks -------------------------------------------------------------------------------
def lock_key(host: str, variant_id: str) -> str:
    return f"{host[4:] if host.startswith('www.') else host}/{variant_id}"


class LockFileError(Exception):
    """The lock file is there but can't be used, so nobody knows what was bought."""


class AutoBuyer:
    """The locks, and the threads that send. ``log(level, msg, context)`` and
    ``announce(entry, context)`` get the ``context`` given to ``trigger`` (the engine's:
    which task it was); ``announce`` also hears of a purchase that was *not* sent
    (outcome ``not_sent``). ``on_change(status)`` runs whenever the locks change."""

    def __init__(self, path: Path, *, get_address: Callable[[], str], log: Callable[[str, str, Any], None],
                 announce: Callable[[dict, Any], None], on_change: Callable[[dict], None] = lambda status: None):
        self.path = Path(path)
        self._get_address = get_address
        self._log = log
        self._announce = announce
        self._on_change = on_change
        self._lock = threading.Lock()
        self._locks: dict[str, dict] | None = None  # None: not (or never properly) loaded
        self._error = ""
        self._crashed: list[dict] = []  # found "sending" when the file was loaded, not announced yet
        self._threads: set[threading.Thread] = set()
        self._closing = False  # send nothing more
        self._closed = False   # and don't wait for (or record) an answer any more

    # -- the file (the caller holds _lock) ---------------------------------------------------
    def _loaded(self) -> dict[str, dict]:
        """The locks, read from the file the first time. Raises LockFileError while it can't
        be read; it is tried again each time, so putting the file right is enough. The file
        is never moved aside: without it, every item would be free to buy again."""
        if self._locks is None:
            try:
                locks = _read_locks(self.path)
            except (OSError, ValueError) as exc:
                self._error = (f"The list of items already bought ({self.path.name} in the data folder) can't be "
                               f"read, so nothing is bought: {getattr(exc, 'strerror', None) or exc}. Restore that "
                               "file from a backup. Deleting it unlocks every item.")
                raise LockFileError(self._error) from None
            for entry in locks.values():
                if entry["outcome"] == SENDING:
                    entry.update(outcome="unknown", detail="MonitorApp closed before Valor answered")
                    self._crashed.append(entry)
            self._locks, self._error = locks, ""
        return self._locks

    def _save(self, locks: dict[str, dict]) -> None:
        """Write ``locks`` durably, and only then make them the current ones."""
        write_json(self.path, {"version": FILE_VERSION, "locks": locks})
        fsync_dir(self.path.parent)
        self._locks = locks

    # -- buying ---------------------------------------------------------------------------------
    def trigger(self, item: BuyItem, *, still_wanted: Callable[[], bool], context: Any = None) -> threading.Thread:
        """The item just came in stock: buy it if it isn't locked, on a thread of its own.
        ``still_wanted`` is asked before the lock is taken and again right before sending."""
        thread = threading.Thread(target=self._run, args=(item, still_wanted, context), name="auto-buy", daemon=True)
        with self._lock:
            self._threads.add(thread)
        thread.start()
        return thread

    def _run(self, item: BuyItem, still_wanted: Callable[[], bool], context: Any) -> None:
        try:
            self._buy(item, still_wanted, context)
        except Exception as exc:  # nothing was sent: _buy handles what happens once it is
            log.exception("auto-buy failed")
            self._log("error", f"Auto-buy didn't send {item.label}: {type(exc).__name__}: {exc}", context)
        finally:
            with self._lock:
                self._threads.discard(threading.current_thread())

    def _buy(self, item: BuyItem, still_wanted: Callable[[], bool], context: Any) -> None:
        quick_task_path(item.host, item.variant_id)  # raises before anything is locked
        address = self._get_address()
        if not address:
            self._log("warning", f"{item.label} is in stock, but auto-buy is off: there is no Valor address in "
                                 "Settings. Nothing was bought.", context)
            return
        if not still_wanted():
            return
        key = lock_key(item.host, item.variant_id)
        entry = {"key": key, "host": item.host, "variant_id": item.variant_id, "title": item.title,
                 "size": item.size, "url": item.url, "image": item.image, "price": item.price,
                 "ts": now_ms(), "outcome": SENDING, "detail": "", "reply": ""}
        with self._lock:
            if self._closing:
                return
            failure = ""
            held = None
            try:
                locks = self._loaded()
                held = locks.get(key)
                if held is None:
                    self._save({**locks, key: entry})
            except LockFileError as exc:
                failure = str(exc)
            except Exception as exc:
                log.exception("could not save the auto-buy lock")
                failure = f"its lock couldn't be saved ({getattr(exc, 'strerror', None) or exc})"
        if failure:
            self._announce({**entry, "outcome": "not_sent", "detail": failure}, context)
            self._changed()
            return
        if held is not None:
            self._log("info", f"{item.label} is in stock again. Auto-buy already used its one try for it, so nothing "
                              "was sent. To allow another buy, reset it in Settings, under Auto-buy.", context)
            return
        if not self._closing and still_wanted():
            self._changed()
            try:
                result = send_quick_task(address, item.host, item.variant_id)
            except Exception as exc:  # a bug: it may have been sent
                log.exception("quick task failed")
                result = Result("unknown", f"{type(exc).__name__}: {exc}")
            self._finish(entry, result, context)
        else:  # stopped, edited or quitting since: nothing was sent, so nothing stays locked
            self._release(key)
            self._changed()

    def _finish(self, entry: dict, result: Result, context: Any) -> None:
        done = {**entry, "outcome": result.outcome, "detail": result.detail, "reply": result.reply}
        with self._lock:
            if self._closed:
                return  # too late to tell anyone: the next start reports it as unknown
            locks = {**(self._locks or {}), entry["key"]: done}
            try:
                self._save(locks)
            except Exception as exc:  # the file still says "sending", which locks it just as well
                log.exception("could not save the auto-buy result")
                self._locks = locks
                self._log("warning", f"Could not save how the auto-buy of {entry['title']} went: {exc}", context)
        self._announce(done, context)
        self._changed()

    def _release(self, key: str) -> None:
        with self._lock:
            try:
                self._save({k: e for k, e in (self._locks or {}).items() if k != key})
            except Exception:  # stays locked: the next start shows it as unknown
                log.exception("could not release an auto-buy lock that was never used")

    # -- everything else -------------------------------------------------------------------------
    def recover(self) -> None:
        """At start: report quick tasks a crash cut off, and a file that can't be read."""
        with self._lock:
            try:
                locks = self._loaded()
                crashed, self._crashed = self._crashed, []
                if crashed:
                    self._save(dict(locks))
            except LockFileError as exc:
                error, crashed = str(exc), []
            except Exception:
                log.exception("could not save the auto-buy locks")
                error = ""
            else:
                error = ""
        if error:
            self._log("error", error, None)
        for entry in crashed:
            self._announce(dict(entry), None)

    def status(self) -> dict:
        """``{"locks": [newest first], "error": ""}``, for the UI."""
        with self._lock:
            try:
                locks = self._loaded()
            except LockFileError:
                locks = {}
            return {"locks": sorted((dict(e) for e in locks.values()), key=lambda e: -e["ts"]), "error": self._error}

    def reset(self, key: Any, ts: Any) -> dict:
        """Allow another buy of one item: only of the lock the user was looking at (``ts``),
        not of a newer one. Buys nothing itself. Raises LookupError or LockFileError with
        a message for the user, or OSError if it couldn't be saved (then it stays locked)."""
        with self._lock:
            locks = self._loaded()
            entry = locks.get(key) if isinstance(key, str) else None
            if entry is None or entry["ts"] != ts:
                raise LookupError("That item isn't locked any more, or was bought again since. Look at the list again.")
            if entry["outcome"] == SENDING:
                raise LookupError("Valor hasn't answered yet. Try again in a few seconds.")
            self._save({k: e for k, e in locks.items() if k != key})
        self._changed()
        return entry

    def close(self, timeout: float) -> None:
        """Quitting: send nothing more, and give a request in flight ``timeout`` s to end."""
        deadline = time.monotonic() + timeout
        with self._lock:
            self._closing = True
            threads = list(self._threads)
        for thread in threads:
            if thread.is_alive():
                thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._closed = True

    def _changed(self) -> None:
        self._on_change(self.status())


def _read_locks(path: Path) -> dict[str, dict]:
    """The locks in the file, {} if there is no file. Raises OSError or ValueError for
    anything that isn't exactly what ``_save`` writes: a guess could unlock an item."""
    for attempt in range(6):
        try:
            raw = path.read_bytes()
            break
        except FileNotFoundError:
            return {}
        except OSError:  # antivirus or a backup tool may hold it for a moment
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        raise ValueError("it is damaged") from None
    if not isinstance(data, dict) or not isinstance(data.get("locks"), dict):
        raise ValueError("it is damaged")
    if data.get("version") != FILE_VERSION:
        raise ValueError("it was made by another version of MonitorApp")
    for key, entry in data["locks"].items():
        if (not isinstance(entry, dict) or entry.get("key") != key or type(entry.get("ts")) is not int
                or entry.get("outcome") not in (SENDING, *OUTCOMES)):
            raise ValueError("it is damaged")
    return data["locks"]


# --- telling the user -----------------------------------------------------------------------
_LOCKED = "This item is now locked: restocks still alert, but nothing more is bought until you reset it in Settings."
_TEXT = {
    "accepted": ("Quick task sent to Valor", 0x2ECC71,
                 "Valor accepted the quick task. That doesn't mean it's bought: MonitorApp can't see the checkout, "
                 "so check Valor."),
    "refused": ("Valor refused the quick task", 0xE74C3C,
                "Valor answered with {detail}, so it probably didn't start. It won't be tried again."),
    "unreachable": ("Couldn't reach Valor", 0xE74C3C,
                    "Nothing was sent ({detail}). Is Valor open, and is its address in Settings right? "
                    "It won't be tried again."),
    "unknown": ("No clear answer from Valor", 0xE67E22,
                "The quick task may or may not have started ({detail}). Check Valor before you reset this. "
                "It won't be sent again."),
    "not_sent": ("Auto-buy didn't send anything", 0xE74C3C, "{detail}"),
}


def outcome_alert(entry: dict) -> Alert:
    """The Activity and Discord message for how a purchase went."""
    headline, color, text = _TEXT[entry["outcome"]]
    detail = entry.get("detail") or "no details"
    if entry["outcome"] == "not_sent":
        detail = detail[:1].upper() + detail[1:]
        detail += "" if detail.endswith(".") else "."
    text = text.format(detail=detail)
    if entry["outcome"] != "not_sent":
        text = f"{text}\n{_LOCKED}"
    name = " – ".join(x for x in (entry.get("title"), entry.get("size")) if x) or f"variant {entry['variant_id']}"
    alert = Alert(kind="auto_buy", title=f"{headline}: {name}", url=entry.get("url") or "",
                  image=entry.get("image") or "", price=entry.get("price") or "", store=entry["host"],
                  description=text, color=color, key=f"{entry['key']}:auto_buy")
    alert.add_field("Valor's answer", entry.get("reply") or "", inline=False)
    return alert
