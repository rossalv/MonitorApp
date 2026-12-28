"""Guards that hold for every test."""

from __future__ import annotations

import pytest

from monitorapp import autobuy


@pytest.fixture(autouse=True)
def only_a_fake_valor(monkeypatch):
    """A quick task can place a real order, so no test may ever reach a real Valor:
    whatever address a test uses, a connection to anything but 127.0.0.1 fails here."""
    real = autobuy.open_connection

    def guarded(host: str, port: int):
        if host != "127.0.0.1":
            raise AssertionError(f"a test tried to reach Valor at {host}:{port}")
        return real(host, port)

    monkeypatch.setattr(autobuy, "open_connection", guarded)
