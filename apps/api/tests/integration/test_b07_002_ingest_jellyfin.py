"""B07-002 / EX36 — Jellyfin/Jelly Leon-adapter met kinderfilter (S-P5-12, ADR-0021).

Draait tegen de simulator ``tests/e2e/sim_jellyfin.py`` (routes en vorm uit de vastgelegde OpenAPI van Jelly Leon
12.4.0) op een eigen poort van 127.0.0.1; daarvoor staat de ontwikkelvlag ``allow_loopback_hub`` aan. Nooit een echte
Jellyfin-, Jelly Leon- of Emby-server.
"""

from __future__ import annotations

import importlib.util
import logging
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from sqlalchemy import select

from search_ai.search.ingest import jellyfin
from search_ai.search.models import DocumentRef
from tests.conftest import FakeHub, idem, pair
from tests.integration.test_b07_001_consent import consent, search
from tests.integration.test_b07_002_ingest_files import admin, reindex, run_ingest, runs, worker
from tests.integration.test_review_p0_qa import _all_rows_as_text

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]

_spec = importlib.util.spec_from_file_location(
    "sim_jellyfin", Path(__file__).resolve().parents[4] / "tests" / "e2e" / "sim_jellyfin.py"
)
assert _spec is not None and _spec.loader is not None
sim_jellyfin = importlib.util.module_from_spec(_spec)
sys.modules["sim_jellyfin"] = sim_jellyfin  # dataclasses zoekt de module op
_spec.loader.exec_module(sim_jellyfin)
KEY = sim_jellyfin.TEST_KEY
item = sim_jellyfin.item


@pytest.fixture
def jf() -> Iterator[tuple[Any, str]]:
    """Simulator in een eigen thread op een vrije poort; geeft (toestand, adres)."""
    sim = sim_jellyfin.JellyfinSim()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(sim_jellyfin.make_app(sim), log_level="warning", lifespan="off"))
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    yield sim, f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(5)
    sock.close()


@pytest.fixture
def client(app_factory: Callable[..., Any], fake_hub: FakeHub) -> Any:
    c = app_factory(allow_loopback_hub=True)  # alleen voor de lokale simulator
    pair(c, fake_hub)
    return c


def jf_source(client: Any, auth: Auth, base: str, scopes: tuple[str, ...] = ("metadata.read",)) -> str:
    body = {"kind": "jellyfin", "name": "Films", "base_url": base, "owner_sub": "user-a", "kid_allowed": True}
    body["classification"] = "internal"  # gevoelig kan nooit voor kinderen
    r = client.post("/search/v1/sources", json=body, headers=idem(admin(auth)))
    assert r.status_code == 201, r.text
    sid = str(r.json()["id"])
    r = client.put(
        f"/search/v1/sources/{sid}/api-key", json={"api_key": KEY}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200, r.text
    assert consent(client, auth, sid, scopes=list(scopes)).status_code == 200
    for who in (
        {"principal_type": "role", "principal_id": "kind"},
        {"principal_type": "user", "principal_id": "user-b"},
    ):
        r = client.post(f"/search/v1/sources/{sid}/access", json=who, headers=idem(admin(auth)))
        assert r.status_code == 201, r.text
    return sid


def ingest(client: Any, auth: Auth, fake_hub: FakeHub, sid: str) -> dict[str, Any]:
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub))
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last is not None
    return dict(last)


def titles(client: Any, auth: Auth, q: str, sub: str, *roles: str) -> list[str]:
    return sorted(i["titel"] for i in search(client, auth, q, sub, *roles)["items"])


def library(sim: Any) -> None:
    sim.items = [
        item("m1", "Nijntje de film", rating="NL-AL", Overview="Konijn op avontuur", Genres=["Animatie"]),
        item("m2", "Bloedbad in de haven", rating="NL-16", Overview="Gangsters", Genres=["Thriller"]),
        item("m3", "Zonder keuring", rating=None, Overview="Onbekende documentaire"),
        item("m4", "Piraten van de baai", rating="PG", Overview="Zeerovers", Tags=["piraat"]),
        item("m5", "Strenge eigen keuring", rating="G", CustomRating="16", Overview="Eigen keuring wint"),
        item("s1", "Dierenvriendjes", kind="Series", rating="TV-Y", Overview="Serie voor peuters"),
        item("z1", "Seizoen 1", kind="Season", SeriesId="s1"),  # geen document; erft TV-Y van de serie
        item("e1", "Aflevering olifant", kind="Episode", SeriesId="s1", SeasonId="z1", SeriesName="Dierenvriendjes"),
        item("s2", "Nachtdienst", kind="Series", rating="TV-MA"),
        item("z2", "Seizoen 1", kind="Season", SeriesId="s2"),
        item("e2", "Aflevering nacht", kind="Episode", SeriesId="s2", SeasonId="z2", SeriesName="Nachtdienst"),
        item("x1", "Muziekmap", kind="MusicAlbum", rating="G"),  # geen geïndexeerd type
    ]


# ------------------------------------------------------------------ positief + EX36 (kinderprofiel)
def test_adult_finds_metadata_kid_never_finds_high_or_missing_rating(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str], clean_db: str
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded", last
    assert last["counts"]["documenten_nieuw"] == 9  # MusicAlbum telt niet

    # volwassene met leesrecht vindt op titel, overzicht, genre en tag
    assert titles(client, auth, "Bloedbad", "user-b") == ["Bloedbad in de haven"]
    assert titles(client, auth, "Konijn", "user-b") == ["Nijntje de film"]
    assert titles(client, auth, "Thriller", "user-b") == ["Bloedbad in de haven"]
    assert titles(client, auth, "piraat", "user-b") == ["Piraten van de baai"]

    # kinderprofiel: alleen keuringen tot en met 6 jaar; ook niet via de exacte titel
    for exact in (
        "Bloedbad in de haven",
        "Zonder keuring",
        "Piraten van de baai",
        "Strenge eigen keuring",
        "Nachtdienst",
        "Aflevering nacht",
    ):
        assert titles(client, auth, exact, "kind-1", "kind") == [], exact
        assert titles(client, auth, exact, "kind-1", "kind", "admin") == [], exact  # kind wint van admin
    assert titles(client, auth, "Nijntje", "kind-1", "kind") == ["Nijntje de film"]
    assert titles(client, auth, "olifant", "kind-1", "kind") == ["Aflevering olifant"]  # erft TV-Y van de serie

    with client.app.state.db.sessions() as s:
        docs = {d.external_id: d for d in s.scalars(select(DocumentRef).where(DocumentRef.source_id == uuid.UUID(sid)))}
    assert {k for k, d in docs.items() if d.kid_safe} == {"item/m1", "item/s1", "item/e1"}
    assert all(d.visibility == "source" and d.uri is None for d in docs.values())

    # HARDE EIS: nul schrijfverzoeken; alleen de twee leesroutes; sleutel niet naar de openbare route
    assert sim.writes() == []
    assert {(r["method"], r["path"]) for r in sim.requests} == {("GET", "/System/Info/Public"), ("GET", "/Items")}
    for r in sim.requests:
        assert "x-emby-token" not in r["headers"] and "api_key" not in r["query"]
        if r["path"] == "/Items":
            assert "authorization" in r["headers"]
            assert r["query"]["enableUserData"] == "false" and "userId" not in r["query"]  # nooit kijkstatus
        else:
            assert "authorization" not in r["headers"]

    # kijkstatus, paden, mediastromen, personen en de sleutel komen nooit in de database
    dump = "\n".join(_all_rows_as_text(clean_db).values())
    for forbidden in ("PlaybackPositionTicks", "987654321987", "/media/films", "ACTEUR-NIET-INDEXEREN", "mkv", KEY):
        assert forbidden not in dump, forbidden


def test_stricter_rating_hides_item_for_kid_on_next_run_and_nothing_else_changes(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base)
    ingest(client, auth, fake_hub, sid)
    again = ingest(client, auth, fake_hub, sid)
    assert again["counts"]["documenten_ongewijzigd"] == 9 and again["counts"]["fragmenten_nieuw"] == 0
    sim.items[0]["OfficialRating"] = "NL-12"
    last = ingest(client, auth, fake_hub, sid)
    assert last["counts"]["documenten_gewijzigd"] == 1
    assert titles(client, auth, "Nijntje", "kind-1", "kind") == []
    assert titles(client, auth, "Nijntje", "user-b") == ["Nijntje de film"]
    assert sim.writes() == []


def test_paging_reads_everything_and_a_library_change_mid_run_deletes_nothing(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sim, base = jf
    monkeypatch.setattr(jellyfin, "PAGE_SIZE", 2)
    sim.items = [item(f"m{i}", f"Film nummer {i}", rating="AL") for i in range(5)]
    sid = jf_source(client, auth, base)
    assert ingest(client, auth, fake_hub, sid)["counts"]["documenten_nieuw"] == 5
    assert [int(r["query"]["startIndex"]) for r in sim.requests if r["path"] == "/Items"] == [0, 2, 4]

    # tweede run: twee films weg en tijdens het lezen komt er een bij -> niet alles gezien, dus niets verwijderd
    sim.items = sim.items[:3]
    sim.added_after_first_page = [item("m9", "Film nummer 9", rating="AL")]
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded" and last["counts"]["documenten_verwijderd"] == 0
    assert last["counts"]["verwijderen_overgeslagen"] is True
    # volgende volledige run ruimt wel op
    last = ingest(client, auth, fake_hub, sid)
    assert last["counts"]["documenten_verwijderd"] == 2


# ------------------------------------------------------------------ R-VEILIG-1: keuring van aflevering, seizoen én serie
def test_episode_is_kid_safe_only_if_episode_season_and_series_all_are(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    ep = "Episode"
    sim.items = [
        # reviewtest: serie voor volwassenen afgeschermd met een eigen keuring, aflevering zelf TV-G
        item("s1", "Vijver", kind="Series", rating="TV-MA", CustomRating="16"),
        item("z1", "Seizoen 1", kind="Season", SeriesId="s1"),
        item("e1", "Aflevering kikker", kind=ep, rating="TV-G", SeriesId="s1", SeasonId="z1"),
        # seizoen met een eigen keuring voor volwassenen in een kinderserie
        item("s2", "Boerderij", kind="Series", rating="TV-Y"),
        item("z2", "Seizoen 2", kind="Season", SeriesId="s2", CustomRating="16"),
        item("e2", "Aflevering koe", kind=ep, rating="TV-Y", SeriesId="s2", SeasonId="z2"),
        # aflevering TV-Y in een TV-MA-serie zonder eigen serie-keuring
        item("s3", "Nachtclub", kind="Series", rating="TV-MA"),
        item("z3", "Seizoen 1", kind="Season", SeriesId="s3"),
        item("e3", "Aflevering eend", kind=ep, rating="TV-Y", SeriesId="s3", SeasonId="z3"),
        # serie of seizoen niet gelezen, of serie zonder keuring: niet kindveilig
        item("e4", "Aflevering zwaan", kind=ep, rating="TV-Y", SeriesId="weg", SeasonId="z1"),
        item("s5", "Bos", kind="Series", rating="TV-Y"),
        item("e5", "Aflevering uil", kind=ep, rating="TV-Y", SeriesId="s5", SeasonId="weg"),
        item("s6", "Zonder keuring", kind="Series", rating=None),
        item("z6", "Seizoen 1", kind="Season", SeriesId="s6"),
        item("e6", "Aflevering mol", kind=ep, rating="TV-Y", SeriesId="s6", SeasonId="z6"),
        # alles veilig: wel vindbaar
        item("s7", "Wei", kind="Series", rating="TV-Y"),
        item("z7", "Seizoen 1", kind="Season", SeriesId="s7", OfficialRating="TV-G"),
        item("e7", "Aflevering lam", kind=ep, rating="TV-G", SeriesId="s7", SeasonId="z7"),
    ]
    sid = jf_source(client, auth, base)
    assert ingest(client, auth, fake_hub, sid)["status"] == "succeeded"
    for q in ("kikker", "koe", "eend", "zwaan", "uil", "mol"):
        assert titles(client, auth, q, "kind-1", "kind") == [], q
        assert titles(client, auth, q, "user-b") != [], q  # volwassene vindt ze wel
    assert titles(client, auth, "lam", "kind-1", "kind") == ["Aflevering lam"]
    # seizoenen zijn geen document; ook seizoenen worden alleen gelezen zonder kijkstatus
    with client.app.state.db.sessions() as s:
        keys = set(s.scalars(select(DocumentRef.external_id).where(DocumentRef.source_id == uuid.UUID(sid))))
    assert not any(k.startswith("item/z") for k in keys)
    assert "Season" in sim.requests[-1]["query"]["includeItemTypes"].split(",")
    assert sim.writes() == []


def test_key_never_in_logs_or_run_on_any_failure(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str], caplog: pytest.LogCaptureFixture
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base)
    caplog.set_level(logging.DEBUG)
    for status, code in ((401, "sleutel_geweigerd"), (403, "sleutel_mist_recht"), (500, "bron_fout")):
        sim.fault = status
        last = ingest(client, auth, fake_hub, sid)
        assert last["status"] == "failed" and last["error_code"] == code
        assert KEY not in str(last)
    assert KEY not in caplog.text and KEY[-12:] not in caplog.text


def test_empty_page_before_the_total_is_not_a_complete_run(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    sim.items = [item(f"m{i}", f"Film nummer {i}", rating="AL") for i in range(3)]
    sid = jf_source(client, auth, base)
    assert ingest(client, auth, fake_hub, sid)["counts"]["documenten_nieuw"] == 3
    sim.empty_pages_from = 1  # server geeft na het eerste item lege pagina's terwijl het totaal 3 blijft
    last = ingest(client, auth, fake_hub, sid)
    assert last["counts"]["documenten_verwijderd"] == 0 and last["counts"]["verwijderen_overgeslagen"] is True


# ------------------------------------------------------------------ negatief: verkeerde kop, versie
def test_x_emby_token_only_is_refused_by_the_server_and_the_run_reports_it(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base)
    monkeypatch.setattr(jellyfin, "auth_headers", lambda key: {"X-Emby-Token": key})  # oude Emby-kop
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "sleutel_geweigerd"
    assert "401" in last["melding_nl"]
    with client.app.state.db.sessions() as s:
        assert s.scalar(select(DocumentRef.id).where(DocumentRef.source_id == uuid.UUID(sid))) is None
    assert sim.writes() == []


def test_unsupported_server_version_reads_nothing(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sim.version = "10.11.0"
    sid = jf_source(client, auth, base)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "versie_niet_ondersteund"
    assert [r["path"] for r in sim.requests] == ["/System/Info/Public"]


@pytest.mark.parametrize(
    ("rating", "safe"),
    [
        ("NL-AL", True),
        ("AL", True),
        ("NL-6", True),
        ("MG6", True),
        ("TV-Y", True),
        ("US:G", True),
        ("Rated G", True),
        ("DE-FSK-6", True),
        ("6+", True),
        ("NL-9", False),
        ("NL-12", False),
        ("PG", False),
        ("TV-PG", False),
        ("TV-Y7", False),
        ("R", False),
        ("NR", False),
        ("Unrated", False),
        ("", False),
        ("   ", False),
        (None, False),
        (6, False),
        ("G/PG", False),
    ],
)
def test_rating_translation_is_fail_closed(rating: Any, safe: bool) -> None:
    assert jellyfin.kid_safe_rating(rating) is safe
