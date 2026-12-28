"""The plugin contract every monitor implements.

To add a new store type, drop a module in ``monitorapp/monitors/`` that defines a
``BaseMonitor`` subclass decorated with ``@register``. The UI builds the
"Add task" form from ``fields`` automatically: no front-end changes needed.
See ``monitors/_template.py`` for a minimal, commented example.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, ClassVar

from ..http import HttpClient

# Alert kinds the UI and Discord know how to style. Monitors may use others;
# they render with the neutral "info" style.
ALERT_KINDS = {
    "new": ("New product", 0x3498DB),
    "new_variant": ("New variant", 0x9B59B6),
    "restock": ("Restock", 0x2ECC71),
    "cart_hold": ("Cart hold", 0x1ABC9C),
    "low_stock": ("Low stock", 0xE67E22),
    "price": ("Price change", 0xF1C40F),
    "available": ("Now available", 0x2ECC71),
    "sold_out": ("Sold out", 0xE74C3C),
    "removed": ("Removed", 0x95A5A6),
    "auto_buy": ("Auto-buy", 0x5865F2),
    "info": ("Update", 0x7289DA),
    "test": ("Test", 0x9B59B6),
}


@dataclass
class Field:
    """One input on the Add-task form.

    kind: text | url | textarea | number | toggle | select | keywords | password
    ``multi`` on a url/textarea field means "one task per line" when adding.
    """

    key: str
    label: str
    kind: str = "text"
    required: bool = False
    default: Any = None
    placeholder: str = ""
    help: str = ""
    options: list[dict] | None = None  # select: [{"value": "x", "label": "X"}]
    min: float | None = None
    max: float | None = None
    multi: bool = False
    advanced: bool = False  # tucked under "Advanced" in the form
    # Key of a toggle (or a list of toggle keys) that makes this field not apply while it
    # is on (while any of them is on): the form greys this field out (its value is kept,
    # so turning the toggle off restores it).
    disabled_by: str | list[str] | None = None
    # Key of a toggle this field belongs to: the form shows the field only while it is on.
    shown_by: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class Alert:
    """What a monitor reports. Rendered as a Discord embed and an Activity card."""

    kind: str
    title: str
    url: str = ""
    image: str = ""
    price: str = ""
    store: str = ""
    description: str = ""
    fields: list[dict] = field(default_factory=list)   # [{"name", "value", "inline"}]
    links: list[dict] = field(default_factory=list)    # [{"label", "url"}] e.g. ATC / sizes
    color: int | None = None
    footer: str = ""
    key: str = ""  # optional stable id (product/variant) for de-duplication
    content: str = ""  # message text above the embed, e.g. a role ping; overrides the global one

    def add_field(self, name: str, value: Any, inline: bool = True) -> "Alert":
        if value not in (None, ""):
            self.fields.append({"name": str(name), "value": str(value), "inline": bool(inline)})
        return self

    def add_link(self, label: str, url: str) -> "Alert":
        if url:
            self.links.append({"label": str(label), "url": str(url)})
        return self

    @property
    def kind_label(self) -> str:
        return ALERT_KINDS.get(self.kind, ALERT_KINDS["info"])[0]

    @property
    def resolved_color(self) -> int:
        if self.color is not None:
            return self.color
        return ALERT_KINDS.get(self.kind, ALERT_KINDS["info"])[1]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["kind_label"] = self.kind_label
        d["color"] = self.resolved_color
        return d


@dataclass(frozen=True)
class BuyItem:
    """One exact item that just came in stock, for ``ctx.auto_buy`` (see autobuy.py)."""

    host: str        # the shop's host, as in its cart links
    variant_id: str  # digits
    title: str = ""
    size: str = ""
    url: str = ""
    image: str = ""
    price: str = ""

    @property
    def label(self) -> str:
        return "“" + (" – ".join(x for x in (self.title, self.size) if x) or f"variant {self.variant_id}") + "”"


class MonitorError(Exception):
    """An expected, user-facing failure (e.g. "store is password protected").
    Logged as-is (no traceback) and retried with backoff like an HTTP error."""


class StopRequested(Exception):
    """Raised by ``ctx.sleep``/``ctx.check_stop`` when the task is being stopped."""


@dataclass
class MonitorContext:
    """Everything a monitor instance gets from the engine."""

    task_id: str
    task_name: str
    config: dict
    state: dict                       # persisted between checks and app restarts
    http: HttpClient
    stop_event: threading.Event
    _log: Callable[[str, str], None]
    _alert: Callable[[Alert], None]
    _mark_dirty: Callable[[], None]
    _set_status: Callable[[str], None] = lambda text: None
    _auto_buy: Callable[[BuyItem], None] = lambda item: None

    def log(self, msg: str, level: str = "info") -> None:
        self._log(level, msg)

    def set_status(self, text: str) -> None:
        """One-line status shown under the task, e.g. "Watching 512 products"."""
        self._set_status(text)

    def alert(self, alert: Alert) -> None:
        self._alert(alert)

    def auto_buy(self, item: BuyItem) -> None:
        """The item the user chose to buy just came in stock (a detection that alerts, never
        the first check). The engine buys it at most once; this returns at once."""
        self._auto_buy(item)

    def save_state(self) -> None:
        """Tell the engine ``state`` changed so it gets written to disk."""
        self._mark_dirty()

    @property
    def stopping(self) -> bool:
        return self.stop_event.is_set()

    def check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested()

    def sleep(self, seconds: float) -> None:
        """Sleep that wakes up immediately when the task is stopped."""
        if seconds > 0 and self.stop_event.wait(seconds):
            raise StopRequested()
        self.check_stop()


class BaseMonitor:
    # --- metadata shown in the UI ----------------------------------------------
    type_id: ClassVar[str] = ""
    name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    color: ClassVar[str] = "#6366f1"     # accent for the store-type badge
    icon: ClassVar[str] = "store"        # icon name the UI knows (see web/js/icons.js)
    fields: ClassVar[list[Field]] = []
    default_delay_ms: ClassVar[int] = 5000
    min_delay_ms: ClassVar[int] = 500
    supports_proxies: ClassVar[bool] = True
    order: ClassVar[int] = 100           # sort order on the store-type picker

    def __init__(self, ctx: MonitorContext):
        self.ctx = ctx
        self.config = ctx.config
        self.state = ctx.state
        self.http = ctx.http

    # --- class-level hooks ------------------------------------------------------
    @classmethod
    def prepare(cls, config: dict, http: HttpClient) -> dict:
        """Called with the user's input before ``validate`` when a task is saved, for a
        lookup at the store that saving needs. Return the config to validate; raise
        ``ValueError("message")`` to reject. The default does nothing."""
        return config

    @classmethod
    def validate(cls, config: dict) -> dict:
        """Normalise and check user input; raise ``ValueError("message")`` to reject.

        The default fills in defaults, coerces toggles/numbers and enforces ``required``.
        Override to add store-specific checks (call ``super().validate`` first).
        """
        out: dict = {}
        for f in cls.fields:
            value = config.get(f.key, f.default)
            if f.kind == "toggle":
                value = bool(value) if value is not None else bool(f.default)
            elif f.kind == "number":
                if value in (None, ""):
                    value = f.default
                else:
                    try:
                        value = float(value)
                    except (TypeError, ValueError):
                        raise ValueError(f"{f.label} must be a number") from None
                    if value == int(value):
                        value = int(value)
                    if f.min is not None and value < f.min:
                        raise ValueError(f"{f.label} must be at least {f.min:g}")
                    if f.max is not None and value > f.max:
                        raise ValueError(f"{f.label} must be at most {f.max:g}")
            elif f.kind == "select":
                allowed = [o["value"] for o in (f.options or [])]
                if value not in allowed:
                    value = f.default if f.default in allowed else (allowed[0] if allowed else value)
            else:
                value = "" if value is None else str(value).strip()
            if f.required and value in ("", None):
                raise ValueError(f"{f.label} is required")
            out[f.key] = value
        return out

    @classmethod
    def target_label(cls, config: dict) -> str:
        """Short text for the Tasks table, e.g. the store's domain."""
        return ""

    @classmethod
    def default_task_name(cls, config: dict) -> str:
        label = cls.target_label(config)
        return f"{cls.name} · {label}" if label else cls.name

    @classmethod
    def meta(cls) -> dict:
        return {
            "type": cls.type_id,
            "name": cls.name,
            "description": cls.description,
            "color": cls.color,
            "icon": cls.icon,
            "fields": [f.to_dict() for f in cls.fields],
            "default_delay_ms": cls.default_delay_ms,
            "min_delay_ms": cls.min_delay_ms,
            "supports_proxies": cls.supports_proxies,
            "order": cls.order,
        }

    # --- instance hooks (run on the task's own thread) --------------------------
    def setup(self) -> None:
        """Called once when the task starts."""

    def check(self) -> None:
        """Do one monitoring pass. Raise on failure; the engine handles backoff,
        proxy rotation and the delay between checks."""
        raise NotImplementedError

    def teardown(self) -> None:
        """Called once when the task stops."""

    # --- conveniences -------------------------------------------------------------
    def log(self, msg: str, level: str = "info") -> None:
        self.ctx.log(msg, level)

    def alert(self, alert: Alert) -> None:
        if not alert.store:
            alert.store = self.target_label(self.config)
        self.ctx.alert(alert)


_REGISTRY: dict[str, type[BaseMonitor]] = {}


def register(cls: type[BaseMonitor]) -> type[BaseMonitor]:
    if not cls.type_id or not cls.name:
        raise ValueError(f"{cls.__name__} needs type_id and name")
    _REGISTRY[cls.type_id] = cls
    return cls


def registry() -> dict[str, type[BaseMonitor]]:
    return dict(_REGISTRY)
