"""Starting point for a new store type.

Copy this file to ``monitors/mystore.py`` (files whose name starts with "_" are
not loaded), then change the metadata and ``check()``. The app picks the new file
up on its next start and builds the "New task" form from ``fields``.

This example watches a URL that answers with JSON such as
``{"title": "Hoodie", "available": true, "price": "$60", "image": "https://..."}``
and alerts when the product comes back in stock (and, if ticked, when it sells out).
"""

from __future__ import annotations

from ..util import host_of, normalize_url
from .base import Alert, BaseMonitor, Field, MonitorError, register


@register  # adds the store type to the "New task" picker
class ExampleMonitor(BaseMonitor):
    # --- metadata shown in the UI ------------------------------------------------------
    type_id = "example"          # saved in tasks.json: never change it once tasks use it
    name = "Example Store"       # label on the store-type picker
    description = "Restock alerts from a product's JSON endpoint"
    color = "#22C55E"            # badge accent
    icon = "store"               # an icon name from web/js/icons.js
    order = 100                  # position on the picker, lowest first
    default_delay_ms = 30_000    # check interval for new tasks
    min_delay_ms = 2_000         # the fastest interval a user may set

    # --- the "New task" form: one Field per input ----------------------------------------
    fields = [
        # multi=True: pasting several URLs (one per line) adds one task for each.
        Field("url", "Product URL", kind="url", required=True, multi=True,
              placeholder="https://example.com/api/products/123"),
        Field("alert_sold_out", "Sold out alerts", kind="toggle", default=False),
    ]

    @classmethod
    def validate(cls, config: dict) -> dict:
        # The base class fills in defaults, converts toggles/numbers and checks `required`.
        out = super().validate(config)
        # Raising ValueError rejects the form and shows the message to the user.
        out["url"] = normalize_url(out["url"])
        return out

    @classmethod
    def target_label(cls, config: dict) -> str:
        # Short text for the Tasks table; also used in the default task name.
        return host_of(config.get("url", ""))

    def check(self) -> None:
        # One monitoring pass. Errors raised here (HTTP 429/404, timeouts, MonitorError)
        # are logged by the engine, which waits, backs off and rotates proxies for you.
        resp = self.http.get(self.config["url"]).raise_for_status()
        try:
            product = resp.json()
            available = bool(product["available"])
        except (ValueError, KeyError, TypeError):
            raise MonitorError("The product URL did not answer with the expected JSON") from None

        self.ctx.set_status("In stock" if available else "Out of stock")

        # self.state is saved to disk, so a restart does not re-alert old news.
        was_available = self.state.get("available")  # None on the very first check
        if was_available == available:
            return
        self.state["available"] = available
        self.ctx.save_state()  # only when it changed: the engine then writes it to disk
        # The first check only records what is there: monitors never alert on it,
        # or every new task would ping for everything already in stock.
        if was_available is None:
            return
        if not available and not self.config.get("alert_sold_out"):
            return
        alert = Alert(kind="restock" if available else "sold_out",
                      title=str(product.get("title") or "Product"), url=self.config["url"],
                      price=str(product.get("price") or ""), image=str(product.get("image") or ""))
        alert.add_field("Status", "In stock" if available else "Sold out")
        self.alert(alert)  # shows in Activity and goes to Discord
