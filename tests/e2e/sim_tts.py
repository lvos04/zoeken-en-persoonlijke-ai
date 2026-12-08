"""Simulator van de ``tts``-app (Wyoming over TCP). ALLEEN voor tests; luistert op 127.0.0.1.

Standen: ``normaal`` (WAV-audio in drie chunks), ``storing`` (sluit direct), ``timeout`` (zwijgt),
``druppel`` (1 byte per 0,15 s), ``corrupt`` (geen geldige JSON), ``te_groot`` (chunk boven de limiet), ``fout`` (Wyoming-``error``)."""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from typing import Any

RATE, WIDTH, CH = 22050, 2, 1


class TtsSim:
    def __init__(self, mode: str = "normaal") -> None:
        self.mode = mode
        self.requests: list[dict[str, Any]] = []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        self.address = f"127.0.0.1:{self.port}"
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.srv.shutdown(socket.SHUT_RDWR)  # maakt een wachtende accept() los, anders blijft de poort bereikbaar
        self.srv.close()

    def _loop(self) -> None:
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _ev(kind: str, data: dict[str, Any] | None = None, payload: bytes = b"") -> bytes:
        head: dict[str, Any] = {"type": kind, "data": data or {}}
        if payload:
            head["payload_length"] = len(payload)
        return json.dumps(head).encode() + b"\n" + payload

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            line = conn.makefile("rb").readline()
            try:
                self.requests.append(json.loads(line))
            except ValueError:
                return
            fmt = {"rate": RATE, "width": WIDTH, "channels": CH}
            if self.mode == "storing":
                return
            if self.mode == "timeout":
                time.sleep(3)
                return
            if self.mode == "druppel":
                with contextlib.suppress(OSError):
                    for b in self._ev("audio-start", fmt) * 100:
                        conn.sendall(bytes([b]))
                        time.sleep(0.15)
                return
            if self.mode == "corrupt":
                conn.sendall(b"dit is geen json\n")
            elif self.mode == "fout":
                conn.sendall(self._ev("error", {"text": "stuk"}))
            elif self.mode == "te_groot":
                conn.sendall(self._ev("audio-start", fmt) + self._ev("audio-chunk", fmt, b"\0" * 70000))
            else:
                conn.sendall(self._ev("audio-start", fmt))
                for _ in range(3):
                    conn.sendall(self._ev("audio-chunk", fmt, b"\x01\x00" * 500))
                conn.sendall(self._ev("audio-stop"))
