"""Monitor plugins. Every module in this package is imported at startup, so a new
store type only needs a new file here (see ``_template.py``)."""

from __future__ import annotations

import importlib
import logging
import pkgutil

from .base import (ALERT_KINDS, Alert, BaseMonitor, BuyItem, Field, MonitorContext, MonitorError, StopRequested,
                   register, registry)

__all__ = ["ALERT_KINDS", "Alert", "BaseMonitor", "BuyItem", "Field", "MonitorContext", "MonitorError",
           "StopRequested", "register", "registry", "load_plugins"]

_log = logging.getLogger("monitorapp.plugins")
_loaded = False


def load_plugins() -> dict[str, type[BaseMonitor]]:
    global _loaded
    if not _loaded:
        for mod in pkgutil.iter_modules(__path__):
            if mod.name in ("base",) or mod.name.startswith("_"):
                continue
            try:
                importlib.import_module(f"{__name__}.{mod.name}")
            except Exception:  # a broken plugin must not take the app down
                _log.exception("Could not load monitor plugin %s", mod.name)
        _loaded = True
    return registry()
