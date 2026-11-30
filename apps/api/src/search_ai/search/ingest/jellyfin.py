"""Jellyfin/Jelly Leon-adapter (B07-002, EX36, ADR-0021): alleen bibliotheekmetadata, nooit media of kijkstatus.

- Routes en schema's uit de vastgelegde OpenAPI van Jelly Leon 12.4.0 (``jelly-leon/docs/openapi/jelly-leon.openapi.json``,
  technisch de Jellyfin-API): ``GET /System/Info/Public`` (zonder sleutel, versiecontrole) en ``GET /Items`` (alleen
  lezen, ``startIndex``/``limit``). Een andere versie geeft ``versie_niet_ondersteund``: niets gelezen, niets verwijderd.
- Sleutel alleen in ``Authorization: MediaBrowser Token="..."`` (12.x zet ``EnableLegacyAuthorization`` uit, dus
  ``X-Emby-Token`` werkt daar niet). Gebruik een API-sleutel van de server (Dashboard → API-sleutels): daarbij schrijft
  de server niets bij; een apparaat-/sessietoken laat de server ``DateLastActivity`` van dat apparaat bijwerken.
- Nooit kijkstatus: ``enableUserData=false`` en zonder ``userId``; ``UserData`` in een antwoord wordt toch genegeerd
  (witte lijst). Geen afspeelinformatie, paden, personen of afbeeldingen; van de mediastromen alleen de
  ondertitelsporen (index, taal, titel) en alleen met ``transcripts.read`` (V-110).
- Leeftijdskeuring → ``Document.kid_safe`` via ``kid_safe_rating``: alleen een keuring tot en met 6 jaar is kindveilig;
  geen of een onbekende keuring is NIET kindveilig. Een aflevering zonder eigen keuring erft die van haar serie.
- Verbinden via ``HubClient``: dezelfde adrescontrole (ook na DNS), time-outs uit ``config.py``, geen redirects of proxy.
- Ondertitels (B07-004, S-P5-16) alleen met scope ``transcripts.read``: ``fields=MediaStreams,Path`` (de al bekende
  sporen; het pad alleen om ``.strm`` te herkennen, nooit opgeslagen) en per extern tekstspoor
  ``GET /Videos/{id}/{id}/Subtitles/{index}/Stream.json`` (``TrackEvents`` met begin- en eindtijd in ticks). Ingebedde
  sporen niet: die laat de server eerst met ffmpeg uit het mediabestand halen. Die route roept
  ``GetPlaybackMediaSources`` met probe aan: bij een ``.strm`` of een video zonder videostroom zou de server analyseren
  en schrijven (V-110), dus voor zulke items gaat er geen ondertitelverzoek uit. Een spoor met het ``MarkerTitle``-token
  van Jelly Leon (F3) krijgt herkomst ``machine_translation`` (Δ-ZK-1). Sporen worden pas in ``load`` gelezen, per batch.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from ...config import Settings
from ...hubclient import HubClient, HubUrlError, validate_hub_url
from ..models import IndexSource
from . import Candidate, Document, Skipped, Transcript
from .immich import _Fail, _s, _when

log = logging.getLogger(__name__)

# (major, minor) waarvan de gebruikte routes en velden tegen de vastgelegde OpenAPI zijn gecontroleerd (ADR-0021)
SUPPORTED = ((12, 4),)
PAGE_SIZE = 500
ITEM_TYPES = ("Movie", "Series", "Episode", "MusicVideo", "Video")
TYPE_NL = {"Movie": "Film", "Series": "Serie", "Episode": "Aflevering", "MusicVideo": "Muziekvideo", "Video": "Video"}
LIST_MAX = 30  # hooguit zoveel genres/tags per item
TICKS_PER_MS = 10_000
TRACKS_MAX = 20  # hooguit zoveel ondertitelsporen per item
CUES_MAX = 20_000  # hooguit zoveel regels per spoor
# shortcut: vaste standaardwaarde van Jelly Leon F3 (B03 F3, instelling MarkerTitle); wijzigt de beheerder die op de
# server, dan herkent de adapter de machinevertaling niet meer: dan een broninstelling hiervoor toevoegen (BG-19).
MARKER_TITLE = "Machinevertaling"
_MARKER = re.compile(rf"(?<![0-9A-Za-zÀ-ÿ]){MARKER_TITLE}(?![0-9A-Za-zÀ-ÿ])", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]{0,200}>|\{\\[^}]{0,200}\}")  # <i>…</i> en ASS-codes als {\an8}
# fouten die de hele bron raken: de overige sporen van deze run worden niet meer gevraagd (opnieuw in de volgende run)
_FATAL = ("sleutel_geweigerd", "sleutel_mist_recht", "bron_niet_bereikbaar", "bron_te_traag", "bron_overbelast")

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


def subtitle_tracks(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Externe tekstondertitels van een item uit ``MediaStreams`` (witte lijst: index, taal, herkomst)."""
    streams = row.get("MediaStreams")
    streams = streams if isinstance(streams, list) else []
    path = row.get("Path")
    # V-110: de ondertitelroute roept GetPlaybackMediaSources(allowMediaProbe=true) aan; bij een .strm of een video
    # zonder videostroom start de server dan een FullRefresh met probe en schrijft hij. Zulke items: niets vragen.
    if not isinstance(path, str) or path.lower().endswith(".strm"):
        return []
    if not any(isinstance(st, dict) and st.get("Type") == "Video" for st in streams):
        return []
    out: list[dict[str, Any]] = []
    for st in streams:
        if not isinstance(st, dict) or st.get("Type") != "Subtitle":
            continue
        idx = st.get("Index")
        if st.get("IsExternal") is not True or st.get("IsTextSubtitleStream") is not True:
            continue  # ingebed of beeldondertitel: niet lezen (zie module-docstring)
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
            continue
        marked = any(_MARKER.search(_s(st.get(f))) for f in ("Title", "DisplayTitle"))
        language = _s(st.get("Language"))[:16] or None
        out.append({"index": idx, "taal": language, "herkomst": "machine_translation" if marked else "existing"})
    return sorted(out, key=lambda t: t["index"])[:TRACKS_MAX]


def parse_cues(data: Any) -> tuple[tuple[int, int, str], ...]:
    """``TrackEvents`` → (begin_ms, eind_ms, tekst); een regel zonder geldig tijdpaar of zonder tekst valt weg."""
    events = data.get("TrackEvents") if isinstance(data, dict) else None
    out: list[tuple[int, int, str]] = []
    for ev in events[:CUES_MAX] if isinstance(events, list) else []:
        if not isinstance(ev, dict):
            continue
        a, b, text = ev.get("StartPositionTicks"), ev.get("EndPositionTicks"), ev.get("Text")
        if not isinstance(a, int) or not isinstance(b, int) or isinstance(a, bool) or isinstance(b, bool):
            continue
        if not isinstance(text, str) or not 0 <= a <= b:
            continue
        clean = " ".join(_TAGS.sub(" ", text).split())
        if clean:
            out.append((a // TICKS_PER_MS, b // TICKS_PER_MS, clean))
    return tuple(sorted(out))


class JellyfinAdapter:
    text_scope = "metadata.read"  # bibliotheekmetadata is de te indexeren tekst; ondertitels: transcripts.read

    def __init__(
        self,
        settings: Settings,
        src: IndexSource,
        key: str | None,
        client: HubClient | None = None,
        *,
        transcripts: bool = False,
    ) -> None:
        self.settings = settings
        self.src = src
        self.key = key
        self.client = client or HubClient(settings)
        self.transcripts = transcripts  # alleen met scope transcripts.read
        self.docs: dict[str, Document] = {}
        self.tracks: dict[str, list[dict[str, Any]]] = {}
        self.base = ""
        self.unreachable = False
        self.missed: dict[str, int] = {}  # niet gelezen ondertitelsporen per foutcode (tellers, geen namen)
        self.hidden = 0
        self.done = False

    def _call(self, base: str, path: str, *, auth: bool = True, max_bytes: int | None = None) -> Any:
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
        if max_bytes is not None and len(resp.content) > max_bytes:
            raise _Fail("te_groot")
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
                    "fields": "Overview,Genres,Tags,CustomRating" + (",MediaStreams,Path" if self.transcripts else ""),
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
        basis = f"{kid_safe}\x00{name}\x00{text}"
        if self.transcripts and kind != "Series":
            # shortcut: de ETag volgt de lijst sporen, niet hun inhoud (de server geeft geen hash of datum per spoor);
            # een ander bestand onder hetzelfde spoor wordt pas gezien als de metadata of de sporen wijzigen
            self.tracks[key] = subtitle_tracks(row)
            basis += "\x00ondertitels\x00" + json.dumps(self.tracks[key], sort_keys=True)
        etag = hashlib.sha256(basis.encode()).hexdigest()[:40]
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
        self.base = base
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
        return {"niet_zichtbaar": self.hidden, **{f"ondertitel_{k}": n for k, n in self.missed.items()}}

    def load(self, candidate: Candidate, *, read_content: bool) -> Document:
        if not read_content:
            raise Skipped("geen_metadata_scope")
        doc = self.docs[candidate.key]
        tracks = self.tracks.get(candidate.key)
        if not tracks:
            return doc
        found: list[Transcript] = []
        missed = 0
        iid = quote(candidate.key.removeprefix("item/"), safe="")
        for t in tracks:
            if self.unreachable:
                self.missed["niet_gevraagd"] = self.missed.get("niet_gevraagd", 0) + 1
                missed += 1
                continue
            # shortcut: de eerste mediabron heeft in Jellyfin de id van het item; andere versies worden niet gelezen
            path = f"/Videos/{iid}/{iid}/Subtitles/{t['index']}/Stream.json"
            try:
                cues = parse_cues(self._call(self.base, path, max_bytes=self.settings.ingest_max_file_bytes))
            except _Fail as exc:
                # nooit Skipped: dan zou het item aan het eind van de run als verdwenen gelden
                self.unreachable = self.unreachable or exc.code in _FATAL  # niet bij elk volgend spoor opnieuw wachten
                self.missed[exc.code] = self.missed.get(exc.code, 0) + 1
                missed += 1
                continue
            if cues:
                ref = f"ondertitel/{t['index']}"
                found.append(Transcript(external_ref=ref, origin=t["herkomst"], language=t["taal"], cues=cues))
        payload = json.dumps([dataclasses.astuple(t) for t in found]).encode()
        sha = hashlib.sha256((doc.text or "").encode() + b"\x00" + payload).hexdigest()
        # een spoor dat nu niet te lezen was: andere ETag, zodat de volgende run het opnieuw probeert
        etag = doc.etag + ("-onvolledig" if missed else "")
        return dataclasses.replace(doc, transcripts=tuple(found), sha256=sha, etag=etag)
