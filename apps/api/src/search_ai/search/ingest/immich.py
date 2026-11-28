"""Immich-adapter (B07-002, ADR-0020): alleen metadata van albums en foto's/video's, nooit beeldbytes of gezichten.

- Routes en schema's uit de upstream-OpenAPI van Immich v3.3.6 (gelijk in v3.4.2): ``GET /api/server/version``,
  ``GET /api/users/me``, ``GET /api/albums`` en ``POST /api/search/metadata`` (cursor-paginering). Een andere versie
  geeft ``versie_niet_ondersteund``: dan wordt er niets gelezen en niets verwijderd.
- Witte lijst: alleen de velden hieronder komen in de index; al het andere in een antwoord (gezichten, personen,
  thumbhash, paden, GPS, checksums, onbekende velden) wordt genegeerd.
- Privé: een album is alleen voor de hele toegangslijst van de bron als de eigenaar van de sleutel het zelf bezit én
  in Immich deelt; elk ander album en elke foto/video krijgt ``visibility='owner'``.
- De API-sleutel komt uit de kluis en gaat alleen in de header ``x-api-key``; hij staat nooit in een log, run of rij.
- Verbinden via ``HubClient``: dezelfde adrescontrole (ook na DNS, bij elke verbinding), time-outs uit ``config.py``,
  geen redirects of proxy, en bij 429 nooit eerder opnieuw dan ``Retry-After``.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session

from ...config import Settings
from ...hubclient import HubClient, HubUrlError, validate_hub_url
from ...security.secrets import load_vault_key
from ...security.vault import Vault
from ..models import IndexSource
from . import Candidate, Document, Skipped

log = logging.getLogger(__name__)

# (major, minor) waarvan de gebruikte routes en velden tegen de upstream-OpenAPI zijn gecontroleerd (ADR-0020)
SUPPORTED = ((3, 3), (3, 4))
PAGE_SIZE = 1000  # maximum van MetadataSearchDto.size
ASSET_VISIBILITY = ("timeline", "archive")  # nooit 'locked' (vergrendelde map) of 'hidden'
TEXT_MAX = 500
EPOCH = datetime.fromtimestamp(0, UTC)


class _Fail(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def api_key(settings: Settings, session: Session, src: IndexSource) -> str | None:
    """De sleutel uit de kluis, of ``None`` (geen referentie of niet te ontsleutelen)."""
    if not src.credential_ref:
        return None
    try:
        return Vault(load_vault_key(settings.secrets_dir)).get(session, src.credential_ref)
    except Exception:  # kapotte of andere kluissleutel: als 'geen sleutel' behandelen, zonder details te loggen
        return None


def _s(value: Any) -> str:
    return value.strip()[:TEXT_MAX] if isinstance(value, str) else ""


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _when(value: Any) -> datetime:
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else EPOCH
    except ValueError:
        return EPOCH
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _doc(key: str, title: str, lines: list[str], mime: str, mtime: datetime, visibility: str) -> Document:
    text = "\n".join(x for x in lines if x)
    raw = text.encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    # ETag over alles wat de index bepaalt: ook een album dat privé wordt telt als wijziging
    etag = hashlib.sha256(f"{visibility}\x00{title}\x00{text}".encode()).hexdigest()[:40]
    return Document(key, title, text, mime, sha, etag, mtime, len(raw), visibility)


class ImmichAdapter:
    text_scope = "metadata.read"  # Immich kent geen content.read: de metadata is de te indexeren tekst

    def __init__(self, settings: Settings, src: IndexSource, key: str | None, client: HubClient | None = None) -> None:
        self.settings = settings
        self.src = src
        self.key = key
        self.client = client or HubClient(settings)
        self.docs: dict[str, Document] = {}
        self.hidden = 0
        self.done = False

    # ------------------------------------------------------------------ HTTP
    def _call(self, base: str, method: str, path: str, body: Any = None, *, auth: bool = True) -> Any:
        headers = {"x-api-key": self.key} if auth and self.key else None
        try:
            resp = self.client.request(method, base, path, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise _Fail("bron_te_traag") from exc
        except httpx.TransportError as exc:
            raise _Fail("bron_niet_bereikbaar") from exc
        if resp.status_code == 401:
            raise _Fail("sleutel_geweigerd")
        if resp.status_code == 403:
            raise _Fail("sleutel_mist_recht")
        if resp.status_code == 429:
            raise _Fail("bron_overbelast")  # Retry-After langer dan HubClient binnen één aanroep wacht: niet inkorten
        if resp.status_code != 200:
            raise _Fail("bron_fout")
        try:
            return resp.json()
        except ValueError as exc:
            raise _Fail("antwoord_onleesbaar") from exc

    # ------------------------------------------------------------------ ophalen (alles vóór de eerste batch)
    def _fetch(self, base: str) -> None:
        ver = self._call(base, "GET", "/api/server/version", auth=False)
        if not isinstance(ver, dict) or (ver.get("major"), ver.get("minor")) not in SUPPORTED:
            raise _Fail("versie_niet_ondersteund")
        me = self._call(base, "GET", "/api/users/me")
        me_id = me.get("id") if isinstance(me, dict) else None
        if not isinstance(me_id, str) or not me_id:
            raise _Fail("antwoord_onleesbaar")
        albums = self._call(base, "GET", "/api/albums")
        if not isinstance(albums, list):
            raise _Fail("antwoord_onleesbaar")
        for album in albums:
            self._album(album, me_id)
        cursor: str | None = None
        while True:
            body: dict[str, Any] = {
                "size": PAGE_SIZE,
                "withExif": True,
                "withPeople": False,
                "filter": {"visibility": {"in": list(ASSET_VISIBILITY)}},
            }
            if cursor:
                body["cursor"] = cursor
            page = self._call(base, "POST", "/api/search/metadata", body)
            assets = _dict(_dict(page).get("assets"))
            items = assets.get("items")
            if not isinstance(items, list):
                raise _Fail("antwoord_onleesbaar")
            for asset in items:
                self._asset(asset, me_id)
            if len(self.docs) > self.settings.ingest_max_files:
                return  # te groot: niet alles gezien, dus niets als 'verdwenen' behandelen
            nxt = assets.get("nextCursor")
            if not isinstance(nxt, str) or not nxt or nxt == cursor:
                break
            cursor = nxt
        self.done = True

    def _album(self, album: Any, me_id: str) -> None:
        if not isinstance(album, dict) or not _s(album.get("id")):
            self.hidden += 1
            return
        users = album.get("albumUsers")
        users = users if isinstance(users, list) else []
        owner = next(
            (
                u["user"].get("id")
                for u in users
                if isinstance(u, dict) and u.get("role") == "owner" and isinstance(u.get("user"), dict)
            ),
            None,
        )
        shared = owner == me_id and album.get("shared") is True
        name = _s(album.get("albumName")) or "Album zonder naam"
        start, end = _s(album.get("startDate"))[:10], _s(album.get("endDate"))[:10]
        count = album.get("assetCount")
        lines = [
            f"Album: {name}",
            _s(album.get("description")),
            f"Periode: {start} t/m {end}" if start and end else "",
            f"{count} foto's en video's" if isinstance(count, int) and not isinstance(count, bool) else "",
        ]
        key = "album/" + _s(album.get("id"))
        mtime = _when(album.get("updatedAt"))
        self.docs[key] = _doc(key, name, lines, "application/x-immich-album", mtime, "source" if shared else "owner")

    def _asset(self, asset: Any, me_id: str) -> None:
        if (
            not isinstance(asset, dict)
            or not _s(asset.get("id"))
            or asset.get("ownerId") != me_id  # alleen eigen foto's van de sleutelhouder
            or asset.get("isTrashed") is not False
            or asset.get("visibility") not in ASSET_VISIBILITY
        ):
            self.hidden += 1
            return
        exif = _dict(asset.get("exifInfo"))
        name = _s(asset.get("originalFileName")) or "Naamloos"
        kind = {"IMAGE": "Foto", "VIDEO": "Video"}.get(_s(asset.get("type")), "Bestand")
        place = ", ".join(x for x in (_s(exif.get("city")), _s(exif.get("state")), _s(exif.get("country"))) if x)
        lines = [name, kind, _s(asset.get("localDateTime"))[:10], _s(exif.get("description")), place]
        key = "asset/" + _s(asset.get("id"))
        mime = _s(asset.get("originalMimeType"))[:120] or "application/octet-stream"
        self.docs[key] = _doc(key, name, lines, mime, _when(asset.get("updatedAt")), "owner")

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
            log.warning("Immich-bron %s: indexeren mislukt (%s)", self.src.id, exc.code)  # nooit de sleutel
            return exc.code
        return None

    def candidates(self) -> Iterator[Candidate]:
        # shortcut: alle metadata staat per run in het geheugen (enkele honderden bytes per item, max ingest_max_files);
        # bij zeer grote bibliotheken overstappen op ophalen per pagina met een stabiele sortering.
        for key in sorted(self.docs):
            d = self.docs[key]
            yield Candidate(key=key, order=key, label=d.title, etag=d.etag, mtime=d.mtime, size=d.size)

    def complete(self) -> bool:
        return self.done

    def skipped(self) -> dict[str, int]:
        return {"niet_zichtbaar": self.hidden}

    def load(self, candidate: Candidate, *, read_content: bool) -> Document:
        if not read_content:
            raise Skipped("geen_metadata_scope")  # zonder metadata.read wordt er niets uit Immich opgeslagen
        return self.docs[candidate.key]
