"""A fake Valor for tests: a raw socket server on 127.0.0.1 (random port) that counts the
quick tasks it gets and can answer, refuse, redirect, hang or drop the connection."""

from __future__ import annotations

import socket
import threading
from contextlib import contextmanager
from typing import Iterator


class FakeValor:
    """mode: "ok" | "500" | "redirect" | "hang" (never answers) | "drop" (closes without an
    answer) | "trickle" (one byte at a time, forever) | "garbage" (not HTTP)"""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.requests: list[str] = []      # request lines, e.g. "GET /quickTask?url=... HTTP/1.1"
        self.headers: list[str] = []       # the raw header block of each request
        self.connections = 0
        self.release = threading.Event()   # set at the end (or by a test) to let "hang" go
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            line, _, rest = data.decode("latin-1").partition("\r\n")
            self.headers.append(rest)
            self.requests.append(line)
            try:
                self._answer(conn)
            except OSError:
                pass  # the client gave up

    def _answer(self, conn: socket.socket) -> None:
        def reply(status: str, body: str = "", extra: str = "") -> None:
            conn.sendall(f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n{extra}\r\n{body}".encode())

        if self.mode == "ok":
            reply("200 OK", "started")
        elif self.mode == "500":
            reply("500 Internal Server Error", "nope")
        elif self.mode == "redirect":
            reply("302 Found", extra=f"Location: {self.url}/elsewhere\r\n")
        elif self.mode == "hang":
            self.release.wait(30)
        elif self.mode == "trickle":
            conn.sendall(b"HTTP/1.1 2")
            while not self.release.wait(0.02):
                conn.sendall(b"0")
        elif self.mode == "garbage":
            conn.sendall(b"what?\r\n\r\n")
        # "drop": just close

    def close(self) -> None:
        self.release.set()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)  # or the accept() in progress takes one more
        except OSError:
            pass
        self._sock.close()


@contextmanager
def fake_valor(mode: str = "ok") -> Iterator[FakeValor]:
    valor = FakeValor(mode)
    try:
        yield valor
    finally:
        valor.close()
