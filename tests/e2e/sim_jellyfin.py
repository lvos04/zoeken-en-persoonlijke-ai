"""Jellyfin/Jelly Leon-simulator voor de ingest-tests (B07-002, EX36, ADR-0021). ALLEEN voor tests; geen productiecode.

Bootst uitsluitend de twee routes na die de adapter gebruikt, met de vorm uit de vastgelegde OpenAPI van Jelly Leon
12.4.0 (``jelly-leon/docs/openapi/jelly-leon.openapi.json``): ``GET /System/Info/Public`` (zonder sleutel) en
``GET /Items`` (``startIndex``/``limit``, ``TotalRecordCount``). Zoals de echte server sinds 12.x
(``EnableLegacyAuthorization`` uit) accepteert hij de sleutel alleen in ``Authorization: MediaBrowser Token="..."``;
``X-Emby-Token`` en ``api_key`` in de query geven 401. Velden als ``Overview``, ``Genres``, ``Tags`` en
``CustomRating`` komen alleen terug als ``fields`` ze vraagt (zoals upstream), ``UserData`` alleen zonder
``enableUserData=false``; ``Path``, ``MediaSources`` en ``People`` zitten er altijd in en moet de adapter negeren.
Elk verzoek wordt vastgelegd (methode, pad, query, kopnamen); elke andere methode of route geeft 405/404, maar telt mee
in ``writes()`` zodat een test kan bewijzen dat er nooit geschreven is.

Los starten: ``uvicorn tests.e2e.sim_jellyfin:app --port 8096`` vanuit de repo-root.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

TEST_KEY = "sim-jellyfin-testsleutel-0123456789abcdef"  # gitleaks:allow - synthetische testsleutel van de simulator
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
OPTIONAL_FIELDS = ("Overview", "Genres", "Tags", "CustomRating")
_TOKEN = re.compile(r'^MediaBrowser\s+(?:.*,\s*)?Token="?([^",]+)"?', re.IGNORECASE)


def item(iid: str, name: str, *, kind: str = "Movie", rating: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "Id": iid,
        "Name": name,
        "Type": kind,
        "IsFolder": kind == "Series",
        "OfficialRating": rating,
        "Overview": extra.pop("Overview", ""),
        "Genres": extra.pop("Genres", []),
        "Tags": extra.pop("Tags", []),
        "CustomRating": extra.pop("CustomRating", None),
        "ProductionYear": extra.pop("ProductionYear", 2020),
        "DateCreated": extra.pop("DateCreated", "2026-01-02T10:00:00.0000000Z"),
        "Path": f"/media/films/{name}.mkv",
        "MediaSources": [{"Path": f"/media/films/{name}.mkv", "Container": "mkv"}],
        "People": [{"Name": "ACTEUR-NIET-INDEXEREN", "Type": "Actor"}],
        "UserData": {"Played": True, "PlaybackPositionTicks": 987654321987, "IsFavorite": True},
        **extra,
    }


@dataclass
class JellyfinSim:
    version: str = "12.4.0"
    keys: set[str] = field(default_factory=lambda: {TEST_KEY})
    items: list[dict[str, Any]] = field(default_factory=list)
    fault: int = 0  # 0 = geen fout; anders deze status op /Items
    empty_pages_from: int | None = None  # vanaf deze startIndex lege pagina's (met het volle totaal)
    added_after_first_page: list[dict[str, Any]] = field(default_factory=list)  # bibliotheek groeit tijdens het lezen
    requests: list[dict[str, Any]] = field(default_factory=list)

    def writes(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] in WRITE_METHODS]


def make_app(sim: JellyfinSim) -> FastAPI:
    app = FastAPI(title="sim-jellyfin")

    @app.middleware("http")
    async def record(request: Request, call_next: Any) -> Any:
        sim.requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.query_params.multi_items()),
                "headers": sorted(k.lower() for k in request.headers),
            }
        )
        if request.method not in ("GET", "HEAD"):
            return JSONResponse({"title": "Method Not Allowed"}, 405)
        return await call_next(request)

    def user(request: Request) -> bool:
        m = _TOKEN.match(request.headers.get("authorization", ""))
        return m is not None and m.group(1) in sim.keys

    @app.get("/System/Info/Public")
    def info() -> Any:
        return {"ServerName": "sim", "Version": sim.version, "ProductName": "Jellyfin Server", "Id": "sim-id"}

    @app.get("/Items")
    def items(request: Request) -> Any:
        if not user(request):
            return JSONResponse({"title": "Unauthorized"}, 401)
        if sim.fault:
            return JSONResponse({"title": "sim"}, sim.fault)
        q = request.query_params
        wanted = {f for v in q.getlist("fields") for f in v.split(",")}
        kinds = {k for v in q.getlist("includeItemTypes") for k in v.split(",")}
        rows = [i for i in sim.items if not kinds or i["Type"] in kinds]
        start, limit = int(q.get("startIndex", 0)), int(q.get("limit", 100_000))
        rows_page = rows[start : start + limit] if sim.empty_pages_from is None else rows[start : sim.empty_pages_from]
        sim.items += sim.added_after_first_page
        sim.added_after_first_page = []
        page = []
        for row in rows_page:
            out = {k: v for k, v in row.items() if k not in OPTIONAL_FIELDS or k in wanted}
            if q.get("enableUserData", "").lower() == "false":
                out.pop("UserData", None)
            page.append(out)
        return {"Items": page, "TotalRecordCount": len(rows), "StartIndex": start}  # totaal vóór de groei

    return app


app = make_app(JellyfinSim())
