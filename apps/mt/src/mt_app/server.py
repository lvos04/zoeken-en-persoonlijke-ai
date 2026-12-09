"""HTTP-dienst van de vertaalapp ``mt`` (B03 §F3.5.4, contract §5; alleen standaardbibliotheek).

Routes: ``GET /healthz``, ``GET /readyz`` (zonder auth), ``GET /translate/v1/models`` en
``POST /translate/v1/batch`` (``Authorization: Bearer <geheim>``).

Volgorde per verzoek (V-039/V-040): eerst de grootte (> 1 MiB -> 413, ook chunked en vóór routering en auth; bij
``Expect: 100-continue`` vóórdat de body komt), dan de route, dan het geheim (constant-time), dan of de motor klaar
is (anders 503 ``engine_unavailable``), dan de volledige invoercontrole (422), dan het taalpaar (422
``language_pair_unsupported``) en pas dan vertalen (één tegelijk; anders 503 ``busy`` met ``Retry-After``).
Logregels bevatten alleen methode, pad, status en duur: nooit tekst, nooit het geheim of de Authorization-header.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import stat
import threading
import time
import uuid
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mt_app.engine import Engine, EngineError, EngineFactory, load_engine

MAX_BODY = 1_048_576
MAX_SEGMENTS = 512
MAX_TEXT = 1000
MAX_ID = 128
DRAIN_LIMIT = 16 * MAX_BODY
SOURCE_LANG, TARGET_LANG = "en", "nl"
NFS4_ACL_XATTRS = ("system.nfs4_acl_xdr", "system.nfs4_acl")
ROUTES = {("GET", "/healthz"), ("GET", "/readyz"), ("GET", "/translate/v1/models"), ("POST", "/translate/v1/batch")}

log = logging.getLogger("mt")


class SecretError(RuntimeError):
    pass


def _nfs4_acl(fd: int) -> bool:
    for name in NFS4_ACL_XATTRS:
        try:
            os.getxattr(fd, name)
            return True
        except OSError:
            continue
    return False


def load_or_create_secret(path: Path) -> bytes:
    """Maakt het geheim één keer aan (0600, nooit overschrijven) en leest het daarna. Zelfde regels als
    ``search_ai.security.secrets``: geen symlink, eigen gewoon bestand, niet schrijfbaar voor anderen; groeps- of
    andere rechten alleen als een NFSv4-ACL van de dataset ze bepaalt (TrueNAS-preset Apps)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(path.parent, 0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass
    else:
        try:
            with suppress(OSError):
                os.fchmod(fd, 0o600)  # een ACL-dataset negeert de 0600 van open()
            os.write(fd, secrets.token_urlsafe(48).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        log.info("nieuw geheim aangemaakt in %s (inhoud wordt nooit gelogd)", path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o002:
            raise SecretError(f"{path}: geen eigen gewoon bestand of schrijfbaar voor iedereen")
        if st.st_mode & 0o077:
            if not _nfs4_acl(fd):
                raise SecretError(f"{path}: rechten {stat.S_IMODE(st.st_mode):o}, verwacht 600")
            with suppress(OSError):
                os.fchmod(fd, 0o600)
        data = os.read(fd, 4096).strip()
    finally:
        os.close(fd)
    if len(data) < 32:
        raise SecretError(f"{path}: geheim te kort")
    return data


class State:
    """Toestand van de dienst; ``ready`` alleen met geheim, geverifieerd artefact en een zelftest die vertaalt."""

    def __init__(self, threads: int) -> None:
        self.threads = threads
        self.secret_digest: bytes | None = None
        self.engine: Engine | None = None
        self.model: dict[str, Any] = {}
        self.reason = "bezig_met_laden"
        self.busy = threading.Semaphore(1)

    @property
    def ready(self) -> bool:
        return self.engine is not None and self.secret_digest is not None


def prepare(
    state: State,
    secret_file: Path,
    model_json: Path,
    model_dir: Path,
    factory: EngineFactory,
    stop: threading.Event,
    interval: float = 30.0,
) -> None:
    """Laadt geheim en motor; lukt iets niet, dan blijft de dienst niet-ready en probeert hij het elke ``interval``
    seconden opnieuw (wacht op rechtenherstel in plaats van te crashen)."""
    while not stop.is_set():
        if state.secret_digest is None:
            try:
                state.secret_digest = hashlib.sha256(load_or_create_secret(secret_file)).digest()
            except (OSError, SecretError) as exc:
                state.reason = "geheim_onbruikbaar"
                log.error(
                    "FOUT: geheim niet bruikbaar (%s). Geef de dataset van /appdata aan gebruiker 568 (apps).", exc
                )
        if state.engine is None and state.secret_digest is not None:
            try:
                engine, model = load_engine(model_json, model_dir, state.threads, factory)
                state.model = model  # eerst het model: ``ready`` hangt aan ``engine`` (geen startrace)
                state.engine = engine
            except EngineError as exc:
                state.reason = exc.code
                log.error("FOUT: vertaalmotor niet klaar (%s): %s", exc.code, exc)
        if state.ready:
            state.reason = ""
            log.info("klaar: model %s, artefact %s", state.model["model_id"], state.model["artefact"]["sha256"])
            return
        stop.wait(interval)


def _check_batch(body: Any, model_id: str) -> list[dict[str, str]]:
    """Volledige invoercontrole (contract §5: als geheel, nooit afkappen). Geeft de fouten (veld + reden)."""
    fouten: list[dict[str, str]] = []

    def fout(veld: str, reden: str) -> None:
        fouten.append({"veld": veld, "fout": reden})

    def text_ok(value: Any, veld: str, nullable: bool) -> None:
        if value is None and nullable:
            return
        if not isinstance(value, str) or (not nullable and not value):
            fout(veld, "verwacht een niet-lege tekst" if not nullable else "verwacht tekst of null")
        elif len(value) > MAX_TEXT:
            fout(veld, f"langer dan {MAX_TEXT} tekens")

    if not isinstance(body, dict):
        return [{"veld": "", "fout": "verwacht een JSON-object"}]
    allowed = {"model_id", "source_lang", "target_lang", "segments", "options"}
    for key in sorted(set(body) - allowed):
        fout(key, "onbekend veld")
    for key in ("model_id", "source_lang", "target_lang"):
        if not isinstance(body.get(key), str) or not body[key]:
            fout(key, "verplicht, niet-lege tekst")
    if isinstance(body.get("model_id"), str) and body["model_id"] and body["model_id"] != model_id:
        fout("model_id", "onbekend model")
    segments = body.get("segments")
    if not isinstance(segments, list) or not segments:
        fout("segments", "verplicht, niet-lege lijst")
    elif len(segments) > MAX_SEGMENTS:
        fout("segments", f"meer dan {MAX_SEGMENTS} segmenten")
    else:
        seen: set[str] = set()
        for i, seg in enumerate(segments):
            veld = f"segments[{i}]"
            if not isinstance(seg, dict):
                fout(veld, "verwacht een object")
                continue
            for key in sorted(set(seg) - {"id", "text", "context_before", "context_after"}):
                fout(f"{veld}.{key}", "onbekend veld")
            sid = seg.get("id")
            if not isinstance(sid, str) or not sid or len(sid) > MAX_ID:
                fout(f"{veld}.id", f"verplicht, tekst van 1 tot {MAX_ID} tekens")
            elif sid in seen:
                fout(f"{veld}.id", "dubbele id")
            else:
                seen.add(sid)
            text_ok(seg.get("text"), f"{veld}.text", nullable=False)
            for key in ("context_before", "context_after"):
                text_ok(seg.get(key), f"{veld}.{key}", nullable=True)
    options = body.get("options", {})
    if not isinstance(options, dict):
        fout("options", "verwacht een object")
    else:
        for key in sorted(set(options) - {"beam_size", "max_length"}):
            fout(f"options.{key}", "onbekend veld")
        for key, top in (("beam_size", 8), ("max_length", 512)):
            value = options.get(key)
            if key in options and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= top):
                fout(f"options.{key}", f"geheel getal van 1 tot {top}")
    return fouten


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mt"
    sys_version = ""
    timeout = 30
    state: State  # gezet door make_server

    # ------------------------------------------------------------------ antwoorden
    def _send(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = {"code": code, "message": message, "details": details or {}, "trace_id": str(uuid.uuid4())}
        self._send(status, body, headers)

    def _too_large(self, drain: bool) -> None:
        """413 zo afsluiten dat de client het antwoord ook echt leest (V-040): antwoord sturen, schrijfkant dicht, de
        rest van de body (begrensd) weglezen."""
        self.close_connection = True
        self._error(413, "payload_too_large", "Het verzoek is groter dan 1 MiB.", {"max_bytes": MAX_BODY})
        if not drain:
            return
        with suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(2)
            left = DRAIN_LIMIT
            while left > 0 and (chunk := self.rfile.read1(min(65536, left))):
                left -= len(chunk)

    # ------------------------------------------------------------------ body
    def _declared_too_large(self) -> bool:
        try:
            return int(self.headers.get("Content-Length", "0")) > MAX_BODY
        except ValueError:
            return False

    def handle_expect_100(self) -> bool:
        if self._declared_too_large():
            self._too_large(drain=False)  # de client heeft de body nog niet gestuurd
            return False
        return super().handle_expect_100()

    def _read_body(self) -> bytes | None:
        """Body met de grens van 1 MiB, ook chunked; ``None`` als er al geantwoord is."""
        te = self.headers.get("Transfer-Encoding")
        cl = self.headers.get("Content-Length")
        if te is not None:
            if te.strip().lower() != "chunked" or cl is not None:
                self.close_connection = True
                self._error(400, "validation_error", "Ongeldige Transfer-Encoding.", {"fouten": []})
                return None
            return self._read_chunked()
        try:
            size = int(cl or "0")
            if size < 0:
                raise ValueError
        except ValueError:
            self.close_connection = True
            self._error(400, "validation_error", "Ongeldige Content-Length.", {"fouten": []})
            return None
        if size > MAX_BODY:
            self._too_large(drain=True)
            return None
        return self.rfile.read(size)

    def _read_chunked(self) -> bytes | None:
        parts: list[bytes] = []
        total = 0
        try:
            while True:
                size_part = self.rfile.readline(1024).split(b";")[0].strip()
                # alleen zuivere hex: int(..., 16) accepteert ook "-1" en "0x1", en read(-1) leest tot EOF
                if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_part):
                    raise ValueError
                size = int(size_part, 16)
                if size < 0:
                    raise ValueError
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(parts)
                total += size
                if total > MAX_BODY:
                    self._too_large(drain=True)
                    return None
                parts.append(self.rfile.read(size))
                self.rfile.readline(1024)
        except (ValueError, OSError):
            self.close_connection = True
            self._error(400, "validation_error", "Ongeldige chunked body.", {"fouten": []})
            return None

    # ------------------------------------------------------------------ logging zonder inhoud
    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        duur = (time.monotonic() - getattr(self, "_start", time.monotonic())) * 1000
        # bij een misvormde verzoekregel zijn ``path`` en ``command`` nog niet gezet
        command = getattr(self, "command", None) or "-"
        log.info("%s %s %s %.0f ms", command, urlsplit(getattr(self, "path", "")).path, code, duur)

    def log_message(self, format: str, *args: Any) -> None:
        # nooit de argumenten (verzoekregel met query): alleen de vaste tekst en hooguit een statuscode
        code = next((int(a) for a in args if isinstance(a, int)), None)
        log.warning("http: %s%s", format.split("%", 1)[0].rstrip(" :,(") or "fout", f" {code}" if code else "")

    # ------------------------------------------------------------------ routes
    def _authorized(self) -> bool:
        digest = self.state.secret_digest
        header = self.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if digest is None:
            self._error(
                503,
                "engine_unavailable",
                "De vertaalmotor is nog niet klaar.",
                {"reason": self.state.reason},
                {"Retry-After": "30"},
            )
            return False
        if scheme.lower() != "bearer" or not token.strip():
            self._error(
                401, "unauthorized", "Aanmelding ontbreekt.", {"reason": "geen_token"}, {"WWW-Authenticate": "Bearer"}
            )
            return False
        given = hashlib.sha256(token.strip().encode()).digest()
        if not hmac.compare_digest(given, digest):  # vaste lengte: geen lengte- of inhoudsorakel
            self._error(
                401,
                "unauthorized",
                "Aanmelding ongeldig.",
                {"reason": "ongeldig_token"},
                {"WWW-Authenticate": "Bearer"},
            )
            return False
        return True

    def _engine_ready(self) -> Engine | None:
        engine = self.state.engine
        if engine is None or not self.state.ready:
            self._error(
                503,
                "engine_unavailable",
                "De vertaalmotor is niet klaar.",
                {"reason": self.state.reason},
                {"Retry-After": "30"},
            )
            return None
        return engine

    def _dispatch(self, body: bytes) -> None:
        path = urlsplit(self.path).path
        if (self.command, path) not in ROUTES:
            self._error(404, "not_found", "Deze route bestaat niet.")
        elif path == "/healthz":
            self._send(200, {"status": "ok"})
        elif path == "/readyz":
            if self.state.ready:
                self._send(200, {"status": "ready", "artifact_sha256": self.state.model["artefact"]["sha256"]})
            else:
                self._send(503, {"status": "not_ready", "reason": self.state.reason})
        elif self._authorized() and (engine := self._engine_ready()) is not None:
            if path == "/translate/v1/models":
                self._models()
            else:
                self._batch(engine, body)

    def _models(self) -> None:
        m = self.state.model
        entry = {
            "id": m["model_id"],
            "pair": m["paar"],
            "revision": m["bron"]["revisie"],
            "artifact_sha256": m["artefact"]["sha256"],
            "license": m["licentie"]["spdx"],
            "quantization": m["artefact"]["kwantisatie"],
            "threads": self.state.threads,
        }
        self._send(200, {"models": [entry]})

    def _batch(self, engine: Engine, raw: bytes) -> None:
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):  # RecursionError: diep geneste JSON
            self._error(
                422,
                "validation_error",
                "De body is geen geldige JSON.",
                {"fouten": [{"veld": "", "fout": "geen JSON"}]},
            )
            return
        fouten = _check_batch(body, self.state.model["model_id"])
        if fouten:
            self._error(422, "validation_error", "De invoer is ongeldig.", {"fouten": fouten})
            return
        if (body["source_lang"], body["target_lang"]) != (SOURCE_LANG, TARGET_LANG):
            self._error(
                422,
                "language_pair_unsupported",
                "Dit taalpaar kent het model niet.",
                {"supported": [f"{SOURCE_LANG}-{TARGET_LANG}"]},
            )
            return
        if not self.state.busy.acquire(blocking=False):
            self._error(503, "busy", "De vertaalmotor is bezig.", {}, {"Retry-After": "2"})
            return
        options = body.get("options", {})
        segments = body["segments"]
        start = time.monotonic()
        try:
            out = engine.translate(
                [s["text"] for s in segments], options.get("beam_size", 4), options.get("max_length", 256)
            )
        except Exception as exc:  # nooit tekst in de log: alleen het soort fout
            log.error("FOUT: vertalen mislukt (%s)", type(exc).__name__)
            out = []
        finally:
            self.state.busy.release()
        if len(out) != len(segments):
            self._error(
                503,
                "engine_unavailable",
                "De vertaalmotor gaf geen bruikbaar antwoord.",
                {"reason": "motorfout"},
                {"Retry-After": "30"},
            )
            return
        self._send(
            200,
            {
                "model_id": self.state.model["model_id"],
                "revision": self.state.model["bron"]["revisie"],
                "segments": [{"id": s["id"], "text": t} for s, t in zip(segments, out, strict=True)],
                "elapsed_ms": round((time.monotonic() - start) * 1000),
            },
        )

    def _handle(self) -> None:
        self._start = time.monotonic()
        body = self._read_body()
        if body is not None:
            self._dispatch(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle


def make_server(state: State, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("MtHandler", (Handler,), {"state": state})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
