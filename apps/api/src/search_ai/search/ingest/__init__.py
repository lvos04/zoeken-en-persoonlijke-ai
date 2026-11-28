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
class Document:
    key: str
    title: str
    text: str | None  # None: alleen metadata (geen scope content.read)
    mime_type: str
    sha256: str | None
    etag: str
    mtime: datetime
    size: int


class Skipped(Exception):
    """Dit document wordt overgeslagen; ``reason`` is een vaste code (binair, te_groot, symlink, …)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Adapter(Protocol):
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


def _files(settings: Settings, src: IndexSource) -> Adapter:
    from ..service import guard_for
    from .files import FilesAdapter

    return FilesAdapter(guard_for(settings, src), settings)


# Eén regel per SOURCE_KINDS (unit-test). None = (nog) niet gebouwd: herindexeren geeft eerlijk 501.
ADAPTERS: dict[str, Callable[[Settings, IndexSource], Adapter] | None] = {
    "files": _files,
    "immich": None,  # S-P5-11
    "jellyfin": None,  # S-P5-12
    "logs": None,  # S-P5-11
}

STATUS_TEXT = "beschikbaar voor {}; capability_unavailable voor {}".format(
    ", ".join(k for k, v in ADAPTERS.items() if v is not None),
    ", ".join(k for k, v in ADAPTERS.items() if v is None),
)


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
