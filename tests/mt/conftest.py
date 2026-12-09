"""Fixtures voor de vertaalapp ``mt``: een deterministische motor, een nep-artefact met echte sha256 in een eigen
``MODEL.json`` en een echte HTTP-dienst op een vrije poort (verzoeken over een echte socket, V-040)."""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "apps" / "mt" / "src"))

from mt_app.engine import artifact_sha256, sha256_file  # noqa: E402
from mt_app.server import State, make_server, prepare  # noqa: E402

REAL_MODEL_JSON = REPO_ROOT / "apps" / "mt" / "MODEL.json"


class FakeEngine:
    """Deterministisch: ``"nl:" + tekst``; houdt bij wat er binnenkwam (zonder het te loggen)."""

    def __init__(self, model_dir: Path, threads: int) -> None:
        self.calls: list[tuple[list[str], int, int]] = []
        self.gate: threading.Event | None = None

    def translate(self, texts: list[str], beam_size: int, max_length: int) -> list[str]:
        self.calls.append((texts, beam_size, max_length))
        if self.gate is not None:
            self.gate.wait(5)
        return ["nl:" + t for t in texts]


def make_artifact(root: Path) -> tuple[Path, Path]:
    """Nep-artefact met dezelfde bestandsnamen als het echte, plus een MODEL.json met de echte herkomstvelden."""
    model_dir = root / "model"
    model_dir.mkdir()
    real = json.loads(REAL_MODEL_JSON.read_text(encoding="utf-8"))
    for name in real["artefact"]["bestanden"]:
        (model_dir / name).write_bytes(f"nep-{name}".encode() * 64)
    files = {p.name: sha256_file(p) for p in model_dir.iterdir()}
    real["artefact"]["bestanden"] = files
    real["artefact"]["sha256"] = artifact_sha256(files)
    model_json = root / "MODEL.json"
    model_json.write_text(json.dumps(real), encoding="utf-8")
    return model_json, model_dir


@dataclass
class Mt:
    port: int
    state: State
    secret: str
    model_json: Path
    model_dir: Path
    engine: FakeEngine | None

    def request(
        self, method: str, path: str, body: Any = None, token: str | None = "", headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        if token == "":
            token = self.secret
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)

    def raw(self, payload: bytes, read_after: bool = True) -> bytes:
        """Ruwe bytes over een socket; leest het antwoord tot de server sluit."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                s.sendall(payload)
            chunks = []
            while read_after:
                try:
                    chunk = s.recv(65536)
                except (ConnectionResetError, TimeoutError):
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)


def start(tmp_path: Path, model_json: Path, model_dir: Path, engine_cls: Any = FakeEngine) -> Iterator[Mt]:
    created: list[Any] = []

    def factory(d: Path, t: int) -> Any:
        created.append(engine_cls(d, t))
        return created[-1]

    state = State(threads=2)
    stop = threading.Event()
    secret_file = tmp_path / "appdata" / "secrets" / "mt_api_key"
    worker = threading.Thread(target=prepare, args=(state, secret_file, model_json, model_dir, factory, stop, 0.05))
    worker.start()
    for _ in range(100):  # tot klaar of een eerste weigerreden
        if state.ready or state.reason != "bezig_met_laden":
            break
        stop.wait(0.05)
    server = make_server(state, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    secret = secret_file.read_text().strip() if secret_file.exists() else ""
    try:
        yield Mt(server.server_address[1], state, secret, model_json, model_dir, created[-1] if created else None)
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        worker.join(2)


@pytest.fixture
def mt(tmp_path: Path) -> Iterator[Mt]:
    model_json, model_dir = make_artifact(tmp_path)
    yield from start(tmp_path, model_json, model_dir)
