"""Immich-simulator voor de ingest-tests (B07-002, ADR-0020). ALLEEN voor tests; geen productiecode.

Bootst uitsluitend de routes na die de adapter gebruikt, met de vorm uit de upstream-OpenAPI van Immich v3.3.6
(``open-api/immich-openapi-specs.json`` op tag v3.3.6): ``GET /api/server/version`` (zonder sleutel),
``GET /api/users/me``, ``GET /api/albums`` en ``POST /api/search/metadata`` (cursor-paginering, ``size`` ≤ 1000).
Sleutel in de header ``x-api-key``. Foutgevallen per route instelbaar: 401, 429 met ``Retry-After``, trage reactie en
extra velden (gezichten, beeldbytes) die de adapter moet negeren. Elk verzoek wordt vastgelegd (methode, pad, tijd).

Los starten: ``uvicorn tests.e2e.sim_immich:app --port 2283`` vanuit de repo-root.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

ME = "1b0e8f9a-3c2d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "2c1f9a0b-4d3e-4f60-9b0c-1d2e3f4a5b6c"
TEST_KEY = "sim-immich-testsleutel-0123456789abcdef"  # gitleaks:allow - synthetische testsleutel van de simulator


def album(aid: str, name: str, *, owner: str = ME, shared: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "id": aid,
        "albumName": name,
        "description": extra.pop("description", ""),
        "albumThumbnailAssetId": None,
        "albumUsers": [{"role": "owner", "user": {"id": owner, "name": "Eigenaar", "email": "eigenaar@sim.test"}}],
        "assetCount": extra.pop("assetCount", 0),
        "createdAt": "2026-01-01T10:00:00.000Z",
        "updatedAt": extra.pop("updatedAt", "2026-01-02T10:00:00.000Z"),
        "startDate": "2025-07-01T00:00:00.000Z",
        "endDate": "2025-07-14T00:00:00.000Z",
        "hasSharedLink": False,
        "isActivityEnabled": True,
        "shared": shared,
        **extra,
    }


def asset(aid: str, name: str, *, owner: str = ME, **extra: Any) -> dict[str, Any]:
    exif = {"description": "", "city": None, "state": None, "country": None} | extra.pop("exifInfo", {})
    return {
        "id": aid,
        "ownerId": owner,
        "originalFileName": name,
        "originalMimeType": "image/jpeg",
        "originalPath": f"/usr/src/app/upload/library/{owner}/{name}",
        "type": "IMAGE",
        "visibility": extra.pop("visibility", "timeline"),
        "isTrashed": extra.pop("isTrashed", False),
        "isArchived": False,
        "isFavorite": False,
        "isOffline": False,
        "isEdited": False,
        "hasMetadata": True,
        "checksum": "c2ltLWNoZWNrc3VtLXZhbi1kZS1mb3Rv",
        "thumbhash": "1QcSHQRnh493V4dIh4eXh1h4kJUI",
        "localDateTime": "2025-07-03T14:12:00.000Z",
        "fileCreatedAt": "2025-07-03T12:12:00.000Z",
        "fileModifiedAt": "2025-07-03T12:12:00.000Z",
        "createdAt": "2025-07-04T08:00:00.000Z",
        "updatedAt": extra.pop("updatedAt", "2025-07-04T08:00:00.000Z"),
        "duration": None,
        "width": 4000,
        "height": 3000,
        "exifInfo": {**exif, "latitude": 52.3791283, "longitude": 4.8973112, "make": "Sim", "model": "Cam"},
        "people": [],
        "tags": [],
        **extra,
    }


@dataclass
class Fault:
    status: int = 0  # 0 = geen fout
    retry_after: str | None = None
    times: int = 1_000_000  # zo vaak, daarna normaal antwoorden
    delay_s: float = 0.0


@dataclass
class ImmichSim:
    version: tuple[int, int, int] = (3, 3, 6)
    keys: dict[str, str] = field(default_factory=lambda: {TEST_KEY: ME})
    albums: list[dict[str, Any]] = field(default_factory=list)
    assets: list[dict[str, Any]] = field(default_factory=list)
    faults: dict[str, Fault] = field(default_factory=dict)  # pad → fout
    requests: list[tuple[float, str, str, bool]] = field(default_factory=list)  # (tijd, methode, pad, sleutel mee)
    ignore_filter: bool = False  # een server die filter.visibility negeert: de adapter moet zelf filteren

    def calls(self, path: str) -> list[float]:
        return [t for t, _m, p, _k in self.requests if p == path]


def make_app(sim: ImmichSim) -> FastAPI:
    app = FastAPI(title="sim-immich")

    def guard(request: Request, public: bool = False) -> JSONResponse | str | None:
        path = request.url.path
        sent = request.headers.get("x-api-key")
        sim.requests.append((time.monotonic(), request.method, path, sent is not None))
        fault = sim.faults.get(path)
        if fault is not None and fault.times > 0:
            fault.times -= 1
            if fault.delay_s:
                time.sleep(fault.delay_s)
            if fault.status:
                headers = {"Retry-After": fault.retry_after} if fault.retry_after else {}
                return JSONResponse({"message": "sim", "statusCode": fault.status}, fault.status, headers=headers)
        if public:
            return None
        user = sim.keys.get(sent or "")
        if user is None:
            return JSONResponse({"message": "Invalid API key", "error": "Unauthorized", "statusCode": 401}, 401)
        return user

    @app.get("/api/server/version")
    def version(request: Request) -> Any:
        refused = guard(request, public=True)
        if refused is not None:
            return refused
        major, minor, patch = sim.version
        return {"major": major, "minor": minor, "patch": patch, "prerelease": None}

    @app.get("/api/users/me")
    def me(request: Request) -> Any:
        user = guard(request)
        if not isinstance(user, str):
            return user
        return {"id": user, "name": "Sim", "email": "sim@sim.test", "isAdmin": False, "faces": ["extra veld"]}

    @app.get("/api/albums")
    def albums(request: Request) -> Any:
        user = guard(request)
        if not isinstance(user, str):
            return user
        return sim.albums

    @app.post("/api/search/metadata")
    async def search(request: Request) -> Any:
        user = guard(request)
        if not isinstance(user, str):
            return user
        body = await request.json()
        size = int(body.get("size", 250))
        if not 1 <= size <= 1000:
            return JSONResponse({"message": "size", "statusCode": 400}, 400)
        allowed = ((body.get("filter") or {}).get("visibility") or {}).get("in")
        rows = [a for a in sim.assets if sim.ignore_filter or allowed is None or a.get("visibility") in allowed]
        start = int(body.get("cursor") or 0)
        page = rows[start : start + size]
        nxt = str(start + size) if start + size < len(rows) else None
        return {
            "albums": {"total": 0, "count": 0, "items": [], "facets": []},
            "assets": {
                "total": len(rows),
                "count": len(page),
                "items": page,
                "facets": [],
                "nextCursor": nxt,
                "nextPage": None,
            },
        }

    return app


app = make_app(ImmichSim())
