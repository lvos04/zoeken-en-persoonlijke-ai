"""B07-006 / I14-14-04 / I25-25-06 / EX44 — opschoonbewijs met controlesom, privacyrapport per gebruiker, export van
de instellingen zonder geheimen, back-uprechten en herindexeren na het terugzetten van een databasekopie (S-P5-19).

Alles draait op tijdelijke mappen, de Hub-simulator en de test-PostgreSQL; nooit een echte NAS, share of app.
Acceptatie (Excel B07-006): *Re-index na restore geeft dezelfde documentset, geen dubbele chunks.*
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from search_ai.migrations import dump_database
from search_ai.search.models import Chunk, DocumentRef, Retention
from search_ai.search.service import EMPTY_CHECKSUM, derived_checksum
from tests.conftest import FakeHub, Shares, idem, pair
from tests.integration.helpers import counts
from tests.integration.test_b07_001_consent import make_source, search
from tests.integration.test_b07_002_ingest_files import active_source, admin, chunk_ids, reindex, run_ingest, worker
from tests.integration.test_review_p0 import _use_client_tools_of_server_version

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]
TEST_KEY = "TESTGEHEIM-sleutel-9f8e7d6c5b4a"  # gitleaks:allow - synthetische testsleutel


def ingest(client: Any, auth: Auth, fake_hub: FakeHub, sid: str) -> None:
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub))


def doc_keys(client: Any, sid: str) -> set[str]:
    with client.app.state.db.sessions() as s:
        return set(s.scalars(select(DocumentRef.external_id).where(DocumentRef.source_id == uuid.UUID(sid))))


def duplicate_chunks(client: Any, sid: str) -> int:
    """Fragmenten die vaker dan één keer voor hetzelfde document (sleutel) met dezelfde tekst bestaan."""
    with client.app.state.db.sessions() as s:
        groups = s.execute(
            select(DocumentRef.external_id, Chunk.text_sha256, func.count())
            .join(Chunk, Chunk.document_id == DocumentRef.id)
            .where(DocumentRef.source_id == uuid.UUID(sid))
            .group_by(DocumentRef.external_id, Chunk.text_sha256)
        ).all()
    return sum(n - 1 for _ext, _sha, n in groups if n > 1)


def _pg_args(db_url: str) -> list[str]:
    u = make_url(db_url)
    return [
        "-h",
        u.host or "127.0.0.1",
        "-p",
        str(u.port or 5432),
        "-U",
        u.username or "postgres",
        "-d",
        u.database or "",
    ]


def _restore(client: Any, db_url: str, dump: Path) -> None:
    """Zet de kopie terug in dezelfde database (zoals een herstel op de NAS: zelfde naam, zelfde querierol)."""
    client.app.state.db.dispose()
    subprocess.run(
        [
            "pg_restore",
            "--clean",
            "--if-exists",
            "--single-transaction",
            "--exit-on-error",
            *_pg_args(db_url),
            str(dump),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


# ------------------------------------------------------------------ 1. opschoonbewijs met controlesom + EX44
def test_purge_records_checksum_and_nothing_of_source_is_findable(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    sid = active_source(client, auth, shares.a)
    ingest(client, auth, fake_hub, sid)
    assert search(client, auth, "verbouwing", "user-a")["items"]
    with client.app.state.db.sessions() as s:
        before = counts(s, sid)
        before_sum = derived_checksum(s, uuid.UUID(sid))
        assert derived_checksum(s, uuid.UUID(sid)) == before_sum  # deterministisch
    assert before["documenten"] == 2 and before["chunks"] >= 2 and before_sum != EMPTY_CHECKSUM
    files_before = shares.checksums()

    r = client.post(
        f"/search/v1/sources/{sid}/revoke", json={"reden": "test"}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200, r.text
    run = r.json()["opschonen"]
    assert run["status"] == "succeeded"
    assert run["counts"]["verwijderd"] == before
    assert run["counts"]["controlesom_verwijderd"] == before_sum
    assert run["verification"]["controlesom_na"] == EMPTY_CHECKSUM == run["verification"]["controlesom_leeg"]
    assert run["verification"]["na_verwijderen"] == {"documenten": 0, "chunks": 0, "embeddings": 0, "transcripten": 0}

    # negatief (EX44): geen fragment meer vindbaar, nergens een rij van de bron, bronbestanden byte-gelijk
    for q in ("verbouwing", "appels", "keuken"):
        assert search(client, auth, q, "user-a")["items"] == []
    with client.app.state.db.sessions() as s:
        assert derived_checksum(s, uuid.UUID(sid)) == EMPTY_CHECKSUM
        assert s.scalar(select(func.count()).select_from(Chunk).where(Chunk.source_id == uuid.UUID(sid))) == 0
    assert shares.checksums() == files_before
    # het bewijs bevat geen inhoud of bestandsnamen
    proof = json.dumps(run)
    assert "verbouwing" not in proof and "offerte" not in proof and str(shares.root) not in proof

    # handmatig opschonen (DELETE /index) legt dezelfde controlesom vast
    sid2 = active_source(client, auth, shares.b, name="B", owner="user-a")
    ingest(client, auth, fake_hub, sid2)
    with client.app.state.db.sessions() as s:
        sum2 = derived_checksum(s, uuid.UUID(sid2))
    r = client.delete(f"/search/v1/sources/{sid2}/index", headers=idem(admin(auth)))
    assert r.status_code == 200, r.text
    assert r.json()["counts"]["controlesom_verwijderd"] == sum2 != EMPTY_CHECKSUM
    assert r.json()["verification"]["controlesom_na"] == EMPTY_CHECKSUM and r.json()["status"] == "succeeded"


# ------------------------------------------------------------------ 2. privacyrapport per gebruiker
def test_privacy_report_shows_own_data_and_nothing_of_others(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    a = active_source(client, auth, shares.a, owner="user-a", name="Prive-A")
    r = client.post(
        f"/search/v1/sources/{a}/access",
        json={"principal_type": "user", "principal_id": "user-c"},
        headers=idem(admin(auth)),
    )
    assert r.status_code == 201, r.text
    ingest(client, auth, fake_hub, a)
    b = make_source(client, auth, str(shares.b), owner="user-b", name="Map-B")["id"]

    rep_a = client.get("/search/v1/privacy/report", headers=auth("viewer", sub="user-a"))
    assert rep_a.status_code == 200, rep_a.text
    body = rep_a.json()
    assert body["gebruiker"] == "user-a" and [s["id"] for s in body["bronnen"]] == [a]
    item = body["bronnen"][0]
    assert item["toestemming"] is True and item["scopes"] == ["content.read", "metadata.read"]
    assert item["afgeleide_data"]["documenten"] == 2 and item["afgeleide_data"]["chunks"] >= 2
    assert {"principal_type": "user", "principal_id": "user-c"} in item["leesrecht"]
    assert {"principal_type": "user", "principal_id": "user-a"} in item["leesrecht"]
    # geen inhoud en geen bestandspaden, ook niet van de eigen bron
    assert "verbouwing" not in rep_a.text and "offerte" not in rep_a.text and str(shares.root) not in rep_a.text

    # negatief: het rapport van B bevat niets van A
    rep_b = client.get("/search/v1/privacy/report", headers=auth("viewer", sub="user-b"))
    assert rep_b.status_code == 200, rep_b.text
    assert [s["id"] for s in rep_b.json()["bronnen"]] == [b]
    for leak in (a, "Prive-A", "user-a", "user-c", "verbouwing", str(shares.a)):
        assert leak not in rep_b.text, leak
    # een gebruiker met leesrecht (C) krijgt het rapport over zichzelf, niet over de bron van A
    rep_c = client.get("/search/v1/privacy/report", headers=auth("viewer", sub="user-c"))
    assert rep_c.status_code == 200 and rep_c.json()["bronnen"] == [] and a not in rep_c.text
    # ook een beheerder krijgt alleen zijn eigen rapport (het overzicht van alle bronnen is /privacy/coverage)
    rep_adm = client.get("/search/v1/privacy/report", headers=admin(auth))
    assert rep_adm.status_code == 200 and rep_adm.json()["bronnen"] == [] and a not in rep_adm.text
    # kinderprofiel en geen token: geweigerd
    kid = client.get("/search/v1/privacy/report", headers=auth("kind", sub="user-a"))
    assert kid.status_code == 403, kid.text
    assert client.get("/search/v1/privacy/report").status_code == 401


# ------------------------------------------------------------------ 3. export van de instellingen zonder geheimen
def test_settings_export_is_versioned_and_contains_no_secrets(
    app_factory: Callable[..., Any], auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = app_factory(allow_loopback_hub=True)  # alleen voor het testadres van de Immich-bron
    pair(client, fake_hub)
    a = active_source(client, auth, shares.a, owner="user-a", name="Documenten")
    ingest(client, auth, fake_hub, a)
    im = client.post(
        "/search/v1/sources",
        json={"kind": "immich", "name": "Foto's", "base_url": "http://127.0.0.1:2283", "owner_sub": "user-a"},
        headers=idem(admin(auth)),
    )
    assert im.status_code == 201, im.text
    im_id = im.json()["id"]
    r = client.put(
        f"/search/v1/sources/{im_id}/api-key", json={"api_key": TEST_KEY}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200, r.text
    with client.app.state.db.sessions() as s:
        s.add(Retention(scope="index_run", source_id=uuid.UUID(a), keep_days=30, updated_by="test"))
        s.commit()

    r1 = client.get("/search/v1/export/settings", headers=admin(auth))
    assert r1.status_code == 200, r1.text
    assert r1.headers["content-disposition"].startswith("attachment;") and r1.headers["cache-control"] == "no-store"
    data = r1.json()
    assert data["formaat"] == "zoeken-en-persoonlijke-ai.instellingen" and data["versie"] == 1
    assert data["index"] == "niet_meegenomen_herbouwbaar"
    by_id = {s["id"]: s for s in data["bronnen"]}
    assert by_id[a]["allowed_paths"] == [str(shares.a)] and by_id[a]["toestemming"]["scopes"] == [
        "content.read",
        "metadata.read",
    ]
    assert {"principal_type": "user", "principal_id": "user-a"} in by_id[a]["leesrechten"]
    assert by_id[im_id]["api_sleutel_ingesteld"] is True and by_id[im_id]["base_url"] == "http://127.0.0.1:2283"
    assert {"scope": "index_run", "source_id": a, "keep_days": 30} in data["bewaartermijnen"]
    assert data["bewaartermijnen_standaard"]["search_query"] == 0

    # negatief: geen sleutel, token, kluisverwijzing of fragmenttekst (zoek op de testgeheimen)
    with client.app.state.db.sessions() as s:
        chunk_texts = list(s.scalars(select(Chunk.text).where(Chunk.source_id == uuid.UUID(a))))
    assert chunk_texts
    for leak in (TEST_KEY, TEST_KEY[-4:], fake_hub.issued_token, "vault://", "credential_ref", *chunk_texts):
        assert leak not in r1.text, leak
    assert "verbouwing" not in r1.text and "appels" not in r1.text

    # versieerbaar: dezelfde stand geeft dezelfde bytes
    r2 = client.get("/search/v1/export/settings", headers=admin(auth))
    assert r2.content == r1.content
    # alleen een beheerder
    assert client.get("/search/v1/export/settings", headers=auth("viewer", sub="user-a")).status_code == 403
    assert client.get("/search/v1/export/settings").status_code == 401


# ------------------------------------------------------------------ 4. back-up: rechten (I14-14-04, V-085)
def test_database_dump_is_private(clean_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from search_ai.config import Settings

    _use_client_tools_of_server_version(clean_db, monkeypatch)
    target = tmp_path / "backups" / "kopie.dump"
    old = os.umask(0o022)  # een ruime umask (standaard in de container) mag geen leesbare dump geven
    try:
        assert dump_database(Settings(database_url=clean_db), target) is True
    finally:
        os.umask(old)
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600 and target.stat().st_size > 0
    # negatief: een mislukte dump laat geen (half) bestand achter
    bad = tmp_path / "backups" / "mislukt.dump"
    wrong = clean_db.rsplit("/", 1)[0] + "/zoek_bestaat_niet"
    assert dump_database(Settings(database_url=wrong), bad) is False
    assert not bad.exists()


# ------------------------------------------------------------------ 5. herindexeren na herstel (acceptatie B07-006)
@pytest.mark.parametrize("copy", ["volledige_kopie", "back-up_van_de_app"])
def test_reindex_after_restore_gives_same_docset_without_duplicates(
    copy: str,
    paired_client: Any,
    auth: Auth,
    shares: Shares,
    fake_hub: FakeHub,
    clean_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = paired_client
    _use_client_tools_of_server_version(clean_db, monkeypatch)
    sid = active_source(client, auth, shares.a)
    ingest(client, auth, fake_hub, sid)
    assert len(doc_keys(client, sid)) == 2
    dump = tmp_path / "kopie.dump"
    if copy == "volledige_kopie":  # zoals een snapshot van de hele database, met index
        subprocess.run(["pg_dump", "-Fc", "-f", str(dump), *_pg_args(clean_db)], check=True, capture_output=True)
    else:  # de back-up die de image vóór een migratie maakt: index, zoekgeschiedenis en transcripten zonder inhoud
        assert dump_database(client.app.state.settings, dump) is True

    # na de kopie verandert de bron nog: een nieuw bestand wordt geïndexeerd
    (shares.a / "nieuw.txt").write_text("Afspraak met de aannemer over het dak.", encoding="utf-8")
    ingest(client, auth, fake_hub, sid)
    expected = doc_keys(client, sid)
    assert len(expected) == 3
    files_before = shares.checksums()

    _restore(client, clean_db, dump)
    restored = doc_keys(client, sid)
    assert len(restored) == (2 if copy == "volledige_kopie" else 0), restored

    ingest(client, auth, fake_hub, sid)
    first = chunk_ids(client, sid)
    ingest(client, auth, fake_hub, sid)
    second = chunk_ids(client, sid)

    assert doc_keys(client, sid) == expected  # dezelfde documentset als de bron nu heeft
    assert set(first) == set(second) == expected
    assert first == second  # tweede herindexering: niets nieuw, dezelfde fragmenten
    assert duplicate_chunks(client, sid) == 0
    assert search(client, auth, "aannemer", "user-a")["items"][0]["titel"] == "nieuw.txt"
    assert shares.checksums() == files_before  # originelen niet aangeraakt
    with client.app.state.db.sessions() as s:
        assert counts(s, sid)["documenten"] == 3
    # het ingest-bewijs zegt dat de tweede run niets nieuws maakte
    r = client.get(f"/search/v1/sources/{sid}/runs", headers=auth("viewer", sub="user-a"))
    last = r.json()["laatste_indexrun"]
    assert last["status"] == "succeeded" and last["counts"]["fragmenten_nieuw"] == 0, json.dumps(last)
