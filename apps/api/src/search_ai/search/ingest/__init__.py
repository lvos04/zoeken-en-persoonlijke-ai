"""Adapterlaag van de ingest (B07-002, ADR-0018).

Eén adapter per bronsoort (``SOURCE_KINDS``). Een adapter levert per document een stabiele sleutel, tekst,
metadata, een hash of ETag en het wijzigingsmoment; de runner (``runner.py``) doet de rest voor elke soort gelijk:
redactie van geheimen, snijden in fragmenten, wijzigingsdetectie en de toestemmingscontrole per batch.
Een adapter schrijft nooit naar de bron.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy.orm import Session

from ...config import Settings
from ..models import IndexSource


@dataclass(frozen=True)
class Candidate:
    """Een document zoals de bron het noemt, zonder inhoud te lezen."""

    key: str  # stabiele sleutel = document_ref.external_id
    order: str  # sorteersleutel in de vaste looprichting: hervatten na een batch gaat verder ná deze sleutel
    label: str  # leesbare naam voor de eigenaar (nooit naar de Hub of een beheerder)
    etag: str
    mtime: datetime
    size: int


@dataclass(frozen=True)
class Transcript:
    """Een bestaande ondertitel bij een media-item (B07-004): alleen tekst met de tijdcodes van de bron zelf."""

    external_ref: str  # stabiele verwijzing binnen het document (bv. ``ondertitel/3``), nooit een pad
    origin: str  # TRANSCRIPT_ORIGINS: 'existing' of 'machine_translation'
    language: str | None
    cues: tuple[tuple[int, int, str], ...]  # (begin_ms, eind_ms, tekst), oplopend; altijd een volledig paar
    kind: str = "subtitle"


@dataclass(frozen=True)
class Document:
    key: str
    title: str
    text: str | None  # None: alleen metadata (geen scope content.read)
    mime_type: str
    sha256: str | None
    etag: str
    mtime: datetime
    size: int
    visibility: str = "source"  # 'owner': alleen de eigenaar van de bron vindt dit document (bv. een privé-album)
    kid_safe: bool = True  # False: nooit voor een kinderprofiel (bv. Jellyfin-item zonder keuring tot en met 6 jaar)
    transcripts: tuple[Transcript, ...] = ()  # alleen met scope transcripts.read


class Skipped(Exception):
    """Dit document wordt overgeslagen; ``reason`` is een vaste code (binair, te_groot, symlink, …)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Adapter(Protocol):
    # scope die nodig is om tekst te indexeren: bij bestanden de inhoud, bij Immich de metadata zelf
    text_scope: str

    def problem(self) -> str | None:
        """Foutcode als de bron nu niet veilig te lezen is (dan faalt de run zonder iets te verwijderen)."""

    def candidates(self) -> Iterator[Candidate]:
        """Alle documenten, oplopend op ``order``."""

    def complete(self) -> bool:
        """Na het aflopen van ``candidates``: is de hele bron gezien (dan mag 'niet gezien' = verdwenen gelden)?"""

    def skipped(self) -> dict[str, int]:
        """Tellers van wat bij het aflopen al is overgeslagen (zonder namen), na een volledige loop."""

    def load(self, candidate: Candidate, *, read_content: bool) -> Document:
        """Leest één document; gooit ``Skipped`` met een reden."""


def _files(settings: Settings, src: IndexSource, _session: Session) -> Adapter:
    from ..service import guard_for
    from .files import FilesAdapter

    return FilesAdapter(guard_for(settings, src), settings)


def _immich(settings: Settings, src: IndexSource, session: Session) -> Adapter:
    from .immich import ImmichAdapter, api_key

    return ImmichAdapter(settings, src, api_key(settings, session, src))


def _jellyfin(settings: Settings, src: IndexSource, session: Session) -> Adapter:
    from ..service import active_scopes
    from .immich import api_key
    from .jellyfin import JellyfinAdapter

    wanted = "transcripts.read" in active_scopes(session, src.id)  # zonder die scope geen enkel ondertitelverzoek
    return JellyfinAdapter(settings, src, api_key(settings, session, src), transcripts=wanted)


# Eén regel per SOURCE_KINDS (unit-test). None = (nog) niet gebouwd: herindexeren geeft eerlijk 501.
# Logs = de bestandenadapter (zelfde padregels en veilig openen); de runner snijdt ze per regel (``chunk_lines``).
ADAPTERS: dict[str, Callable[[Settings, IndexSource, Session], Adapter] | None] = {
    "files": _files,
    "immich": _immich,
    "jellyfin": _jellyfin,
    "logs": _files,
}

# Leesbare reden bij een mislukte run (``index_run.error_detail.melding_nl``); nooit een sleutel of bronantwoord.
PROBLEM_TEXT_NL = {
    "geen_leeswortels": "Er zijn geen geldige leeswortels ingesteld.",
    "bron_niet_bereikbaar": "De bron is niet bereikbaar.",
    "niet_alleen_lezen": "De map is niet als alleen-lezen gekoppeld; er is niets gelezen.",
    "geen_sleutel": "Er is nog geen API-sleutel voor deze bron ingesteld.",
    "adres_ongeldig": "Het adres van de bron voldoet niet (meer) aan de adresregels.",
    "sleutel_geweigerd": "De bron weigert de API-sleutel (401). Maak een nieuwe sleutel en stel die opnieuw in.",
    "sleutel_mist_recht": (
        "De API-sleutel mist een recht (403). Immich: nodig zijn user.read, album.read en asset.read; "
        "Jellyfin/Jelly Leon: gebruik een API-sleutel van de server."
    ),
    "bron_overbelast": "De bron vraagt langer te wachten (429 met Retry-After); vraag het indexeren later opnieuw aan.",
    "bron_te_traag": "De bron antwoordde niet binnen de ingestelde tijd.",
    "bron_fout": "De bron gaf een onverwachte fout; er is niets verwijderd.",
    "antwoord_onleesbaar": "Het antwoord van de bron had een onverwachte vorm; er is niets verwijderd.",
    "versie_niet_ondersteund": "Deze versie van de bron-app wordt (nog) niet ondersteund; er is niets gelezen.",
}


CUE_SPAN_MS = 10_000  # een fragment beslaat hooguit zoveel tijd: "Zoek moment" landt hooguit zo ver vóór de regel


def chunk_cues(
    cues: tuple[tuple[int, int, str], ...], size: int, span_ms: int = CUE_SPAN_MS
) -> list[tuple[int, int, str]]:
    """Ondertitels: opeenvolgende regels samen tot ``size`` tekens en ``span_ms`` tijd; de tijden komen uit de regels."""
    if size <= 0:
        raise ValueError("ongeldige fragmentgrootte")
    out: list[tuple[int, int, str]] = []
    start = end = -1
    parts: list[str] = []
    for a, b, text in cues:
        if parts and (len(" ".join(parts)) + 1 + len(text) > size or a - start > span_ms):
            out.append((start, end, " ".join(parts)))
            parts = []
        if not parts:
            start, end = a, b
        parts.append(text[:size])
        end = max(end, b)
    if parts:
        out.append((start, end, " ".join(parts)))
    return out


_MISSING = ", ".join(k for k, v in ADAPTERS.items() if v is None)
STATUS_TEXT = "beschikbaar voor " + ", ".join(k for k, v in ADAPTERS.items() if v is not None)
if _MISSING:
    STATUS_TEXT += "; capability_unavailable voor " + _MISSING


def chunk_lines(value: str, size: int) -> list[tuple[int, int, str]]:
    """Logs: fragmenten van hele regels tot ``size`` tekens, zonder overlap; alleen een te lange regel wordt gesneden."""
    if size <= 0:
        raise ValueError("ongeldige fragmentgrootte")
    out: list[tuple[int, int, str]] = []

    def add(a: int, b: int) -> None:
        if value[a:b].strip():
            out.append((a, b, value[a:b]))

    start = end = 0
    for line in value.splitlines(keepends=True):
        stop = end + len(line)
        if stop - start > size and end > start:
            add(start, end)
            start = end
        while stop - start > size:
            add(start, start + size)
            start += size
        end = stop
    if end > start:
        add(start, end)
    return out


def chunk_text(value: str, size: int, overlap: int) -> list[tuple[int, int, str]]:
    """Vaste grootte met overlap: ``(start, eind, tekst)`` per fragment. Lege of alleen-witruimte-tekst: geen."""
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError("ongeldige fragmentgrootte of overlap")
    out: list[tuple[int, int, str]] = []
    start = 0
    while start < len(value):
        end = min(start + size, len(value))
        piece = value[start:end]
        if piece.strip():
            out.append((start, end, piece))
        if end == len(value):
            break
        start = end - overlap
    return out
