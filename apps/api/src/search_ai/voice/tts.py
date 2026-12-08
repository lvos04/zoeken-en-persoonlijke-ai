"""Client voor de optionele ``tts``-app (Piper, Wyoming over TCP) — B15-004.

Contract §1 (model-apps): alleen loopback, RFC 1918 of ULA (``fc00::/7``), uitdrukkelijk niet ``100.64.0.0/10``, geen
link-local en niets publieks; de controle gebeurt na DNS-resolutie bij elke verbinding. Wyoming kent geen redirects.
Time-outs: 5 s verbinden, 15 s per leesactie. Audio blijft in het geheugen: er wordt nooit iets op schijf of in de
database gezet. Wyoming kent geen geheim, dus er is hier ook geen geheim te bewaren.
"""

from __future__ import annotations

import io
import ipaddress
import json
import re
import socket
import time
import wave
from collections.abc import Callable, Iterable
from typing import Any

from ..config import Settings

MAX_LINE = 8192  # één koptekstregel van een event
MAX_DATA = 4096  # aparte data-blok bij een event
MAX_CHUNK = 64 * 1024  # payload van één audio-chunk
MAX_AUDIO = 8 * 1024 * 1024  # totaal aan PCM-bytes
MAX_EVENTS = 4096
MAX_TOTAL_S = 60.0  # harde bovengrens voor één uitspraak
_NETS = tuple(
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7")
)
_NAME = re.compile(r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")

Resolver = Callable[..., Iterable[tuple[Any, ...]]]


class TtsError(Exception):
    """Storing van de ``tts``-app of een ongeldig antwoord; ``code`` is kort en bevat nooit tekst of audio."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in _NETS)


def parse_address(raw: str | None) -> tuple[str, int] | None:
    """``host:port`` of ``[v6]:port`` → (host, poort). ``None`` bij leeg, ongeldig of een verboden IP-adres."""
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    m = re.fullmatch(r"\[([0-9a-f:.]+)\]:(\d{1,5})|([^:/@\s\[\]]+):(\d{1,5})", raw)
    if m is None:
        return None
    host, port = (m.group(1), int(m.group(2))) if m.group(1) else (m.group(3), int(m.group(4)))
    if not 1 <= port <= 65535:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # een naam: geen getalvormen (2130706433, 0x7f.1, 010.0.0.1) en geen ongeldige tekens; het opgeloste adres
        # wordt bij elke verbinding opnieuw gecontroleerd
        if re.fullmatch(r"[\d.]+|0x.*", host) or not _NAME.fullmatch(host):
            return None
        return host, port
    return (host, port) if ip_allowed(ip) else None


def configured(settings: Settings) -> tuple[str, int] | None:
    return parse_address(settings.tts_address)


def _connect(host: str, port: int, settings: Settings, resolver: Resolver, deadline: float) -> socket.socket:
    try:
        infos = list(resolver(host, port, type=socket.SOCK_STREAM))
    except OSError as exc:
        raise TtsError("naam_niet_gevonden") from exc
    addrs: list[str] = []
    for info in infos:
        raw = str(info[4][0])
        try:
            ip = ipaddress.ip_address(raw)  # een adres met %zone is geen geldig IP en valt hier af
        except ValueError as exc:
            raise TtsError("adres_niet_toegestaan") from exc
        if not ip_allowed(ip):  # één verboden adres weigert de hele naam
            raise TtsError("adres_niet_toegestaan")
        if raw not in addrs:
            addrs.append(raw)
    if not addrs:
        raise TtsError("naam_niet_gevonden")
    for addr in addrs:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TtsError("time_out")
        try:
            return socket.create_connection((addr, port), timeout=min(settings.http_connect_timeout_s, left))
        except OSError:
            continue
    raise TtsError("verbinden_mislukt")


class _Reader:
    """Eigen leesbuffer: vóór ELKE ``recv()`` wordt de resterende tijd tot ``deadline`` gecontroleerd (slowloris)."""

    def __init__(self, sock: socket.socket, read_timeout: float, deadline: float) -> None:
        self.sock, self.read_timeout, self.deadline = sock, read_timeout, deadline
        self.buf = bytearray()

    def _fill(self) -> bool:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TtsError("time_out")
        self.sock.settimeout(min(self.read_timeout, left))
        chunk = self.sock.recv(65536)
        self.buf += chunk
        return bool(chunk)

    def line(self) -> bytes:
        while True:
            i = self.buf.find(b"\n", 0, MAX_LINE + 1)
            if i >= 0:
                data = bytes(self.buf[: i + 1])
                del self.buf[: i + 1]
                return data
            if len(self.buf) > MAX_LINE or not self._fill():
                raise TtsError("ongeldig_antwoord")

    def block(self, n: int) -> bytes:
        while len(self.buf) < n:
            if not self._fill():
                raise TtsError("ongeldig_antwoord")
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data


def _length(value: Any, limit: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= limit:
        raise TtsError("ongeldig_antwoord")
    return value


def _event(r: _Reader) -> tuple[str, dict[str, Any], bytes]:
    try:
        head = json.loads(r.line())
        if not isinstance(head, dict) or not isinstance(head.get("type"), str):
            raise ValueError
        data = head.get("data") or {}
        dlen, plen = _length(head.get("data_length", 0), MAX_DATA), _length(head.get("payload_length", 0), MAX_CHUNK)
        if dlen:
            extra = json.loads(r.block(dlen))
            if not isinstance(data, dict) or not isinstance(extra, dict):
                raise ValueError
            data = {**data, **extra}
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError) as exc:
        raise TtsError("ongeldig_antwoord") from exc
    return head["type"], data, r.block(plen) if plen else b""


def _format(data: dict[str, Any]) -> tuple[int, int, int]:
    rate, width, ch = data.get("rate"), data.get("width"), data.get("channels")
    if not (isinstance(rate, int) and 8000 <= rate <= 48000 and width in (1, 2, 4) and ch in (1, 2)):
        raise TtsError("ongeldig_antwoord")
    return rate, int(width), int(ch)


def synthesize(settings: Settings, text: str, resolver: Resolver = socket.getaddrinfo) -> bytes:
    """Eén ``synthesize`` bij de ``tts``-app → WAV-bytes. ``TtsError`` bij elke storing; nooit gedeeltelijke audio."""
    addr = configured(settings)
    if addr is None:
        raise TtsError("niet_ingesteld")
    deadline = time.monotonic() + MAX_TOTAL_S
    sock = _connect(*addr, settings, resolver, deadline)
    try:
        data: dict[str, Any] = {"text": text}
        if settings.tts_voice:
            data["voice"] = {"name": settings.tts_voice}
        sock.settimeout(settings.http_read_timeout_s)
        sock.sendall(json.dumps({"type": "synthesize", "data": data}).encode() + b"\n")
        r = _Reader(sock, settings.http_read_timeout_s, deadline)
        fmt: tuple[int, int, int] | None = None
        pcm = bytearray()
        for _ in range(MAX_EVENTS):
            kind, d, payload = _event(r)
            if kind == "audio-start":
                if fmt is not None:
                    raise TtsError("ongeldig_antwoord")
                fmt = _format(d)
            elif kind == "audio-chunk":
                if fmt is None or _format(d) != fmt:
                    raise TtsError("ongeldig_antwoord")
                pcm += payload
                if len(pcm) > MAX_AUDIO:
                    raise TtsError("te_groot")
            elif kind == "audio-stop":
                break
            elif kind == "error":
                raise TtsError("engine_fout")
        else:
            raise TtsError("ongeldig_antwoord")
    except OSError as exc:  # inclusief socket.timeout
        raise TtsError("time_out" if isinstance(exc, TimeoutError) else "verbinding_verbroken") from exc
    finally:
        sock.close()
    if fmt is None or not pcm or len(pcm) % (fmt[1] * fmt[2]):
        raise TtsError("ongeldig_antwoord")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setframerate(fmt[0])
        w.setsampwidth(fmt[1])
        w.setnchannels(fmt[2])
        w.writeframes(bytes(pcm))
    return buf.getvalue()
