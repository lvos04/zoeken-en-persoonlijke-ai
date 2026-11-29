"""Jellyfin/Jelly Leon-adapter (B07-002, EX36, ADR-0021): alleen bibliotheekmetadata, nooit media of kijkstatus.

- Routes en schema's uit de vastgelegde OpenAPI van Jelly Leon 12.4.0 (``jelly-leon/docs/openapi/jelly-leon.openapi.json``,
  technisch de Jellyfin-API): ``GET /System/Info/Public`` (zonder sleutel, versiecontrole) en ``GET /Items`` (alleen
  lezen, ``startIndex``/``limit``). Een andere versie geeft ``versie_niet_ondersteund``: niets gelezen, niets verwijderd.
- Sleutel alleen in ``Authorization: MediaBrowser Token="..."`` (12.x zet ``EnableLegacyAuthorization`` uit, dus
  ``X-Emby-Token`` werkt daar niet). Gebruik een API-sleutel van de server (Dashboard → API-sleutels): daarbij schrijft
  de server niets bij; een apparaat-/sessietoken laat de server ``DateLastActivity`` van dat apparaat bijwerken.
- Nooit kijkstatus: ``enableUserData=false`` en zonder ``userId``; ``UserData`` in een antwoord wordt toch genegeerd
  (witte lijst). Geen afspeelinformatie, paden, mediastromen, personen of afbeeldingen (V-110).
- Leeftijdskeuring → ``Document.kid_safe`` via ``kid_safe_rating``: alleen een keuring tot en met 6 jaar is kindveilig;
  geen of een onbekende keuring is NIET kindveilig. Een aflevering zonder eigen keuring erft die van haar serie.
- Verbinden via ``HubClient``: dezelfde adrescontrole (ook na DNS), time-outs uit ``config.py``, geen redirects of proxy.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode

import httpx

from ...config import Settings
from ...hubclient import HubClient, HubUrlError, validate_hub_url
from ..models import IndexSource
from . import Candidate, Document, Skipped
from .immich import _Fail, _s, _when

log = logging.getLogger(__name__)

# (major, minor) waarvan de gebruikte routes en velden tegen de vastgelegde OpenAPI zijn gecontroleerd (ADR-0021)
SUPPORTED = ((12, 4),)
PAGE_SIZE = 500
ITEM_TYPES = ("Movie", "Series", "Episode", "MusicVideo", "Video")
TYPE_NL = {"Movie": "Film", "Series": "Serie", "Episode": "Aflevering", "MusicVideo": "Muziekvideo", "Video": "Video"}
LIST_MAX = 30  # hooguit zoveel genres/tags per item

# Keuringen tot en met 6 jaar in elk ratingsysteem van Jellyfin waarin de tekst voorkomt
# (Emby.Server.Implementations/Localization/Ratings/*.json, score <= 6; zelfde grens als JLT-11: MaxParentalRating 6).
# Alles wat hier niet staat (ook "PG", "Unrated", "NR" of een lege keuring) is NIET kindveilig: fail-closed.
KID_SAFE_RATINGS = frozenset(
    {
        "AL", "KT", "TOUS", "6", "MG6", "0", "0+", "6+", "ALL", "U", "G", "TV-G", "TV-Y", "APPROVED",
        "FSK 0", "FSK-0", "FSK0", "FSK 6", "FSK-6", "FSK6", "AB 0", "AB 6",
    }
)  # fmt: skip
_PREFIX = re.compile(r"^(?:RATED\s*:?\s*)?(?:[A-Z]{2}\s*[-:]\s*)?(.+)$")


def kid_safe_rating(rating: Any) -> bool:
    """``True`` alleen voor een bekende keuring tot en met 6 jaar; ``NL-6``, ``US:G`` en ``Rated G`` tellen mee."""
    if not isinstance(rating, str) or not rating.strip():
        return False
    value = " ".join(rating.upper().split())
    if value in KID_SAFE_RATINGS:
        return True
    m = _PREFIX.match(value)
    return m is not None and m.group(1).strip() in KID_SAFE_RATINGS


def auth_headers(key: str) -> dict[str, str]:
    return {"Authorization": f'MediaBrowser Token="{key}"'}


def _strings(value: Any) -> list[str]:
    return [x for x in (_s(v) for v in value[:LIST_MAX]) if x] if isinstance(value, list) else []


def _ratings(row: dict[str, Any] | None) -> list[str]:
    """Officiële en eigen keuring (Jellyfin laat de eigen voorgaan; beide moeten veilig zijn)."""
    return [r for r in (_s(row.get("OfficialRating")), _s(row.get("CustomRating"))) if r] if row else []


class JellyfinAdapter:
    text_scope = (
        "metadata.read"  # bibliotheekmetadata is de te indexeren tekst; ondertitels (transcripts.read): S-P5-16
    )

    def __init__(self, settings: Settings, src: IndexSource, key: str | None, client: HubClient | None = None) -> None:
        self.settings = settings
        self.src = src
        self.key = key
        self.client = client or HubClient(settings)
        self.docs: dict[str, Document] = {}
        self.hidden = 0
        self.done = False

    def _call(self, base: str, path: str, *, auth: bool = True) -> Any:
        headers = auth_headers(self.key) if auth and self.key else None
        try:
            resp = self.client.request("GET", base, path, headers=headers)  # nooit een andere methode
        except httpx.TimeoutException as exc:
            raise _Fail("bron_te_traag") from exc
        except httpx.TransportError as exc:
            raise _Fail("bron_niet_bereikbaar") from exc
        if resp.status_code == 401:
            raise _Fail("sleutel_geweigerd")
        if resp.status_code == 403:
            raise _Fail("sleutel_mist_recht")
        if resp.status_code == 429:
            raise _Fail("bron_overbelast")
        if resp.status_code != 200:
            raise _Fail("bron_fout")
        try:
            return resp.json()
        except ValueError as exc:
            raise _Fail("antwoord_onleesbaar") from exc

    def _fetch(self, base: str) -> None:
        info = self._call(base, "/System/Info/Public", auth=False)
        version = info.get("Version") if isinstance(info, dict) else None
        parts = version.split(".") if isinstance(version, str) else []
        if len(parts) < 2 or not all(p.isdigit() for p in parts[:2]) or (int(parts[0]), int(parts[1])) not in SUPPORTED:
            raise _Fail("versie_niet_ondersteund")
        rows: list[dict[str, Any]] = []
        total: int | None = None
        start = 0
        while True:
            query = urlencode(
                {
                    "recursive": "true",
                    "includeItemTypes": ",".join((*ITEM_TYPES, "Season")),  # seizoen alleen voor de keuring
                    "fields": "Overview,Genres,Tags,CustomRating",
                    "enableUserData": "false",
                    "enableImages": "false",
                    "sortBy": "DateCreated,SortName",
                    "sortOrder": "Ascending",
                    "startIndex": start,
                    "limit": PAGE_SIZE,
                }
            )
            page = self._call(base, f"/Items?{query}")
            items = page.get("Items") if isinstance(page, dict) else None
            count = page.get("TotalRecordCount") if isinstance(page, dict) else None
            if not isinstance(items, list) or not isinstance(count, int) or isinstance(count, bool):
                raise _Fail("antwoord_onleesbaar")
            if total is None:
                total = count
            elif count != total:
                break  # bibliotheek veranderde tijdens het lezen: niet alles gezien, dus niets als 'verdwenen' behandelen
            rows += [i for i in items if isinstance(i, dict)]
            self.hidden += len(items) - sum(isinstance(i, dict) for i in items)
            start += len(items)
            if len(rows) > self.settings.ingest_max_files:
                return  # te groot: niet alles gezien
            if start >= count:
                self.done = True
                break
            if not items:
                break  # lege pagina vóór het totaal: niet alles gezien
        parents = {_s(r.get("Id")): r for r in rows if r.get("Type") in ("Series", "Season")}
        for row in rows:
            if row.get("Type") != "Season":
                self._item(row, parents)

    def _item(self, row: dict[str, Any], parents: dict[str, dict[str, Any]]) -> None:
        iid, kind = _s(row.get("Id")), _s(row.get("Type"))
        if not iid or kind not in ITEM_TYPES:
            self.hidden += 1
            return
        name = _s(row.get("Name")) or "Naamloos"
        ratings = _ratings(row)
        kid_safe = bool(ratings)
        if kind == "Episode":
            # R-VEILIG-1: aflevering, seizoen én serie moeten alle veilig zijn; ontbreekt serie, seizoen of
            # de keuring van de serie, dan niet kindveilig (een seizoen zonder eigen keuring erft die van de serie)
            serie = parents.get(_s(row.get("SeriesId"))) or {}
            seizoen = parents.get(_s(row.get("SeasonId"))) or {}
            ok = serie.get("Type") == "Series" and seizoen.get("Type") == "Season" and bool(_ratings(serie))
            extra = [*_ratings(seizoen), *_ratings(serie)] if ok else []
            kid_safe = ok and bool(ratings or extra) and all(kid_safe_rating(r) for r in ratings + extra)
            ratings = ratings or extra
        else:
            kid_safe = kid_safe and all(kid_safe_rating(r) for r in ratings)
        year = row.get("ProductionYear")
        genres, tags = _strings(row.get("Genres")), _strings(row.get("Tags"))
        lines = [
            name,
            TYPE_NL[kind],
            f"Serie: {_s(row.get('SeriesName'))}" if kind == "Episode" and _s(row.get("SeriesName")) else "",
            str(year) if isinstance(year, int) and not isinstance(year, bool) else "",
            _s(row.get("Overview")),
            f"Genres: {', '.join(genres)}" if genres else "",
            f"Tags: {', '.join(tags)}" if tags else "",
            f"Leeftijd: {' / '.join(ratings)}" if ratings else "Leeftijd: geen keuring",
        ]
        text = "\n".join(x for x in lines if x)
        raw = text.encode("utf-8")
        key = "item/" + iid
        etag = hashlib.sha256(f"{kid_safe}\x00{name}\x00{text}".encode()).hexdigest()[:40]
        self.docs[key] = Document(
            key=key,
            title=name,
            text=text,
            mime_type=f"application/x-jellyfin-{kind.lower()}",
            sha256=hashlib.sha256(raw).hexdigest(),
            etag=etag,
            mtime=_when(row.get("DateCreated")),
            size=len(raw),
            kid_safe=kid_safe,
        )

    # ------------------------------------------------------------------ Adapter-protocol
    def problem(self) -> str | None:
        if not self.key:
            return "geen_sleutel"
        try:
            base = validate_hub_url(
                self.src.base_url, allow_loopback=self.settings.allow_loopback_hub, label="Het adres van de bron"
            )
        except HubUrlError:
            return "adres_ongeldig"
        try:
            self._fetch(base)
        except _Fail as exc:
            log.warning("Jellyfin-bron %s: indexeren mislukt (%s)", self.src.id, exc.code)  # nooit de sleutel
            return exc.code
        return None

    def candidates(self) -> Iterator[Candidate]:
        # shortcut: alle metadata per run in het geheugen (max ingest_max_files), zoals bij Immich (ADR-0020)
        for key in sorted(self.docs):
            d = self.docs[key]
            yield Candidate(key=key, order=key, label=d.title, etag=d.etag, mtime=d.mtime, size=d.size)

    def complete(self) -> bool:
        return self.done

    def skipped(self) -> dict[str, int]:
        return {"niet_zichtbaar": self.hidden}

    def load(self, candidate: Candidate, *, read_content: bool) -> Document:
        if not read_content:
            raise Skipped("geen_metadata_scope")
        return self.docs[candidate.key]
