"""B07-002 / EX43 — Immich-adapter (S-P5-11, ADR-0020): alleen metadata, privé-albums alleen voor de eigenaar.

Draait tegen de Immich-simulator ``tests/e2e/sim_immich.py`` (routes en vorm uit de upstream-OpenAPI van Immich v3.3.6)
op een eigen poort van 127.0.0.1; daarvoor staat de ontwikkelvlag ``allow_loopback_hub`` aan. Nooit een echte Immich.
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
from sqlalchemy import select, update

from search_ai.search.models import Chunk, DocumentRef, IndexSource
from tests.conftest import FakeHub, Shares, idem, pair
from tests.integration.test_b07_001_consent import consent, make_source, search
from tests.integration.test_b07_002_ingest_files import admin, reindex, run_ingest, runs, worker
from tests.integration.test_review_p0_qa import _all_rows_as_text

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]

_spec = importlib.util.spec_from_file_location(
    "sim_immich", Path(__file__).resolve().parents[4] / "tests" / "e2e" / "sim_immich.py"
)
assert _spec is not None and _spec.loader is not None
sim_immich = importlib.util.module_from_spec(_spec)
sys.modules["sim_immich"] = sim_immich  # dataclasses zoekt de module op
_spec.loader.exec_module(sim_immich)
KEY = sim_immich.TEST_KEY


@pytest.fixture
def immich() -> Iterator[tuple[Any, str]]:
    """Simulator in een eigen thread op een vrije poort; geeft (toestand, adres)."""
    sim = sim_immich.ImmichSim()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(sim_immich.make_app(sim), log_level="warning", lifespan="off"))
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


def immich_source(client: Any, auth: Auth, base: str, *, key: str | None = KEY, owner: str = "user-a") -> str:
    body = {"kind": "immich", "name": "Foto's", "base_url": base, "owner_sub": owner}
    r = client.post("/search/v1/sources", json=body, headers=idem(admin(auth)))
    assert r.status_code == 201, r.text
    sid = str(r.json()["id"])
    if key is not None:
        r = client.put(
            f"/search/v1/sources/{sid}/api-key", json={"api_key": key}, headers=idem(auth("viewer", sub=owner))
        )
        assert r.status_code == 200, r.text
        assert r.json()["credential_last4"] == key[-4:] and key not in r.text
    r = consent(client, auth, sid, sub=owner, scopes=["metadata.read"])
    assert r.status_code == 200, r.text
    return sid


def ingest(client: Any, auth: Auth, fake_hub: FakeHub, sid: str, **overrides: Any) -> dict[str, Any]:
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub, **overrides))
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last is not None
    return dict(last)


def titles(client: Any, auth: Auth, q: str, sub: str) -> list[str]:
    return sorted(i["titel"] for i in search(client, auth, q, sub)["items"])


def library(sim: Any) -> None:
    me, other = sim_immich.ME, sim_immich.OTHER
    sim.albums = [
        sim_immich.album("a1", "Vakantie Toscane", description="Rondreis door Toscane", assetCount=2),
        sim_immich.album("a2", "Familiedag", shared=True, description="Gedeeld met de familie"),
        sim_immich.album("a3", "Buurtfeest", owner=other, shared=True),  # van een ander, met mij gedeeld
    ]
    sim.assets = [
        sim_immich.asset("f1", "IMG_0001.jpg", exifInfo={"description": "zonsondergang", "city": "Siena"}),
        sim_immich.asset("f2", "geheim.jpg", visibility="locked"),  # vergrendelde map
        sim_immich.asset("f3", "prullenbak.jpg", isTrashed=True),
        sim_immich.asset("f4", "vreemd.jpg", owner=other),
    ]
    assert me != other


# ------------------------------------------------------------------ positief + EX43: privé-album
def test_metadata_findable_for_owner_private_album_not_for_other_user(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str]
) -> None:
    sim, base = immich
    library(sim)
    sid = immich_source(client, auth, base)
    r = client.post(
        f"/search/v1/sources/{sid}/access",
        json={"principal_type": "user", "principal_id": "user-b"},
        headers=idem(admin(auth)),
    )
    assert r.status_code == 201, r.text

    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded", last
    assert last["counts"]["documenten_nieuw"] == 4  # drie albums en één eigen, zichtbare foto
    assert last["counts"]["overgeslagen"]["niet_zichtbaar"] == 2  # prullenbak en foto van een ander

    # eigenaar vindt alles, ook op metadata (beschrijving, plaats)
    assert titles(client, auth, "Toscane", "user-a") == ["Vakantie Toscane"]
    assert titles(client, auth, "Siena", "user-a") == ["IMG_0001.jpg"]
    assert titles(client, auth, "Familiedag", "user-a") == ["Familiedag"]
    assert titles(client, auth, "Buurtfeest", "user-a") == ["Buurtfeest"]
    # EX43: gebruiker B met leesrecht op de bron vindt alleen het door A gedeelde album
    for q in ("Toscane", "Siena", "zonsondergang", "Buurtfeest", "IMG_0001"):
        assert titles(client, auth, q, "user-b") == [], q
    assert titles(client, auth, "Familiedag", "user-b") == ["Familiedag"]

    with client.app.state.db.sessions() as s:
        docs = {d.external_id: d for d in s.scalars(select(DocumentRef).where(DocumentRef.source_id == uuid.UUID(sid)))}
    assert set(docs) == {"album/a1", "album/a2", "album/a3", "asset/f1"}  # nooit vergrendeld, prullenbak of ander
    assert {k: d.visibility for k, d in docs.items()} == {
        "album/a1": "owner",
        "album/a2": "source",
        "album/a3": "owner",
        "asset/f1": "owner",
    }
    assert all(d.uri is None and d.owner_sub == "user-a" for d in docs.values())

    # alleen de vier leesroutes, nooit een miniatuur, origineel of schrijfverzoek; sleutel niet naar /server/version
    paths = {(m, p, k) for _t, m, p, k in sim.requests}
    assert paths == {
        ("GET", "/api/server/version", False),
        ("GET", "/api/users/me", True),
        ("GET", "/api/albums", True),
        ("POST", "/api/search/metadata", True),
    }

    # tweede run: niets nieuw; album dat privé wordt, is daarna ook voor B weg
    again = ingest(client, auth, fake_hub, sid)
    assert again["counts"]["fragmenten_nieuw"] == 0 and again["counts"]["documenten_ongewijzigd"] == 4
    sim.albums[1]["shared"] = False
    ingest(client, auth, fake_hub, sid)
    assert titles(client, auth, "Familiedag", "user-b") == []
    assert titles(client, auth, "Familiedag", "user-a") == ["Familiedag"]


# ------------------------------------------------------------------ negatief: beeldbytes, gezichten, onbekende velden
def test_locked_and_hidden_photos_stay_out_even_if_immich_ignores_the_filter(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str]
) -> None:
    sim, base = immich
    sim.ignore_filter = True  # de adapter vertrouwt niet op het filter van de server
    sim.assets = [
        sim_immich.asset("f1", "gewoon.jpg"),
        sim_immich.asset("f2", "kluis.jpg", visibility="locked"),
        sim_immich.asset("f3", "verborgen.jpg", visibility="hidden"),
    ]
    sid = immich_source(client, auth, base)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded", last
    assert last["counts"]["overgeslagen"]["niet_zichtbaar"] == 2
    with client.app.state.db.sessions() as s:
        keys = set(s.scalars(select(DocumentRef.external_id).where(DocumentRef.source_id == uuid.UUID(sid))))
    assert keys == {"asset/f1"}


def test_image_bytes_faces_and_unknown_fields_never_reach_the_database(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str], clean_db: str
) -> None:
    sim, base = immich
    sim.albums = [sim_immich.album("a1", "Strand", faces=[{"name": "GEZICHT-OMA-TRUUS"}])]
    sim.assets = [
        sim_immich.asset(
            "f1",
            "strand.jpg",
            exifInfo={"description": "zandkasteel"},
            people=[{"id": "p1", "name": "PERSOON-OPA-KEES", "faces": [{"boundingBoxX1": 10}]}],
            thumbnail="BEELDBYTES-/9j/4AAQSkZJRgABAQ",
            onverwachtVeld="ONVERWACHT-VELD-77",
        )
    ]
    sid = immich_source(client, auth, base)
    assert ingest(client, auth, fake_hub, sid)["status"] == "succeeded"
    assert titles(client, auth, "Strand", "user-a") == ["Strand"]
    assert titles(client, auth, "zandkasteel", "user-a") == ["strand.jpg"]
    dump = "\n".join(_all_rows_as_text(clean_db).values())
    for forbidden in (
        "GEZICHT-OMA-TRUUS",
        "PERSOON-OPA-KEES",
        "boundingBox",
        "BEELDBYTES",
        "ONVERWACHT-VELD-77",
        "1QcSHQRnh493V4dIh4eXh1h4kJUI",  # thumbhash
        "/usr/src/app/upload",  # pad in Immich
        "52.3791283",  # GPS
        "c2ltLWNoZWNrc3VtLXZhbi1kZS1mb3Rv",  # checksum
        KEY,  # de sleutel staat alleen versleuteld in de kluis
    ):
        assert forbidden not in dump, forbidden


# ------------------------------------------------------------------ negatief: 401 en sleutelbeheer
def test_401_fails_run_with_readable_reason_and_no_key_in_logs(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str], caplog: pytest.LogCaptureFixture
) -> None:
    sim, base = immich
    library(sim)
    sid = immich_source(client, auth, base)
    sim.keys = {}  # sleutel ingetrokken in Immich
    caplog.set_level(logging.DEBUG)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "sleutel_geweigerd"
    assert "401" in last["melding_nl"] and "sleutel" in last["melding_nl"]
    assert any("sleutel_geweigerd" in r.getMessage() for r in caplog.records)
    assert KEY not in caplog.text and KEY[-12:] not in caplog.text
    with client.app.state.db.sessions() as s:
        assert s.scalar(select(DocumentRef.id).where(DocumentRef.source_id == uuid.UUID(sid))) is None
    view = client.get(f"/search/v1/sources/{sid}", headers=auth("viewer", sub="user-a")).json()
    assert view["credential_ref_present"] is True and view["credential_last4"] == KEY[-4:]
    assert KEY not in str(view)


def test_api_key_route_rules_and_revoke_removes_the_key(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str], clean_db: str, shares: Shares
) -> None:
    _sim, base = immich
    sid = immich_source(client, auth, base, key=None)
    url = f"/search/v1/sources/{sid}/api-key"
    body = {"api_key": KEY}
    # geen eigenaar, kinderprofiel: bestaan niet lekken
    assert client.put(url, json=body, headers=idem(auth("viewer", sub="user-b"))).status_code == 404
    assert client.put(url, json=body, headers=idem(auth("kind", sub="user-a"))).status_code == 404
    # headerinjectie en te korte sleutels: 422, zonder de waarde in het antwoord
    for bad in ("kort", KEY + "\r\nX-Evil: 1", KEY + " spatie"):
        r = client.put(url, json={"api_key": bad}, headers=idem(auth("viewer", sub="user-a")))
        assert r.status_code == 422 and bad not in r.text, bad
    # zonder sleutel: run mislukt eerlijk, niets gelezen
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "geen_sleutel"
    assert client.put(url, json=body, headers=idem(auth("viewer", sub="user-a"))).status_code == 200
    assert KEY not in "\n".join(_all_rows_as_text(clean_db).values())
    # een bestandsbron heeft geen sleutel
    files = make_source(client, auth, str(shares.a))
    r = client.put(f"/search/v1/sources/{files['id']}/api-key", json=body, headers=idem(admin(auth)))
    assert r.status_code == 422 and r.json()["code"] == "sleutel_niet_voor_bronsoort"
    # intrekken verwijdert ook de sleutel uit de kluis
    r = client.post(f"/search/v1/sources/{sid}/revoke", json={}, headers=idem(auth("viewer", sub="user-a")))
    assert r.status_code == 200, r.text
    with client.app.state.db.sessions() as s:
        assert s.get(IndexSource, uuid.UUID(sid)).credential_ref is None  # type: ignore[union-attr]
    assert f"vault://bron/{sid}" not in _all_rows_as_text(clean_db)["vault_secret"]


# ------------------------------------------------------------------ negatief: 429, traag, versie, adres
def test_429_waits_at_least_retry_after_and_never_shortens_a_long_wait(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str]
) -> None:
    sim, base = immich
    library(sim)
    sid = immich_source(client, auth, base)
    sim.faults["/api/albums"] = sim_immich.Fault(status=429, retry_after="2", times=1)
    assert ingest(client, auth, fake_hub, sid)["status"] == "succeeded"
    first, second = sim.calls("/api/albums")
    assert second - first >= 2.0, second - first

    # Retry-After langer dan de adapter binnen één run wacht: niet eerder opnieuw, de run mislukt eerlijk
    sim.requests.clear()
    sim.faults["/api/albums"] = sim_immich.Fault(status=429, retry_after="120", times=1)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "bron_overbelast"
    assert len(sim.calls("/api/albums")) == 1
    with client.app.state.db.sessions() as s:  # mislukte run verwijdert niets
        assert len(list(s.scalars(select(DocumentRef.id).where(DocumentRef.source_id == uuid.UUID(sid))))) == 4


def test_slow_response_hits_the_configured_read_timeout(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str]
) -> None:
    sim, base = immich
    library(sim)
    sid = immich_source(client, auth, base)
    sim.faults["/api/users/me"] = sim_immich.Fault(delay_s=2.0)
    started = time.monotonic()
    last = ingest(client, auth, fake_hub, sid, http_read_timeout_s=0.5, http_max_attempts=1)
    assert last["status"] == "failed" and last["error_code"] == "bron_te_traag"
    assert time.monotonic() - started < 10
    assert sim.calls("/api/albums") == []


def test_unsupported_immich_version_reads_nothing(
    client: Any, auth: Auth, fake_hub: FakeHub, immich: tuple[Any, str]
) -> None:
    sim, base = immich
    library(sim)
    sim.version = (2, 5, 0)
    sid = immich_source(client, auth, base)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "versie_niet_ondersteund"
    assert [p for _t, _m, p, _k in sim.requests] == ["/api/server/version"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:2283",
        "http://127.1:2283",
        "http://0x7f000001:2283",
        "http://2130706433:2283",
        "http://localhost:2283",
        "http://[::1]:2283",
        "http://169.254.169.254",
        "http://immich.test:2283/api",
        "http://gebruiker:ww@immich.test:2283",
    ],
)
def test_base_url_check_cannot_be_bypassed_with_other_spellings(
    app_factory: Callable[..., Any], auth: Auth, fake_hub: FakeHub, url: str
) -> None:
    prod = app_factory()  # zonder ontwikkelvlag, zoals in de image
    pair(prod, fake_hub)
    body = {"kind": "immich", "name": "Foto's", "base_url": url, "owner_sub": "user-a"}
    r = prod.post("/search/v1/sources", json=body, headers=idem(admin(auth)))
    assert r.status_code == 422 and r.json()["code"] == "base_url_ongeldig", (url, r.text)


def test_adapter_checks_the_address_again_before_connecting(
    app_factory: Callable[..., Any], auth: Auth, fake_hub: FakeHub
) -> None:
    prod = app_factory()
    pair(prod, fake_hub)
    sid = immich_source(prod, auth, "http://immich.test:2283")
    with prod.app.state.db.sessions() as s:  # adres achteraf (buiten de API om) naar loopback gezet
        s.execute(update(IndexSource).where(IndexSource.id == uuid.UUID(sid)).values(base_url="http://127.0.0.1:2283"))
        s.commit()
    last = ingest(prod, auth, fake_hub, sid)
    assert last["status"] == "failed" and last["error_code"] == "adres_ongeldig"
    with prod.app.state.db.sessions() as s:
        assert s.scalar(select(Chunk.id).where(Chunk.source_id == uuid.UUID(sid))) is None


# ------------------------------------------------------------------ miniaturen: via de Hub
def test_thumbnail_request_is_501_via_the_hub(client: Any, auth: Auth) -> None:
    r = client.get(f"/search/v1/documents/{uuid.uuid4()}/thumbnail", headers=auth("viewer", sub="user-a"))
    assert r.status_code == 501 and r.json()["code"] == "capability_unavailable"
    assert r.json()["details"]["capability"] == "search.thumbnail" and "Hub" in r.json()["message"]
