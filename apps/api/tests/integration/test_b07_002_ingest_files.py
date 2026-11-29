"""B07-002 — Ingest voor bestanden (S-P5-10): adapterlaag, worker-stap in kleine batches, wijzigingsdetectie,
redactie van geheimen en de toestemmingscontrole per batch.

Alles draait tegen tijdelijke mappen en de Hub-simulator; er wordt nooit een echte NAS, share of app aangesproken.
Acceptatie (Excel B07-002): *Verwijderde bron verwijdert gekoppelde embeddings zonder originele data te wijzigen.*
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, text, update

from search_ai.search import ingest
from search_ai.search.models import Chunk, DocumentRef, Embedding, IndexRun, PrivacyConsent
from search_ai.worker import Worker
from tests.conftest import FakeHub, Shares, idem
from tests.integration.helpers import counts
from tests.integration.test_b07_001_consent import consent, make_source, search

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]
ADMIN = ("admin",)


def admin(auth: Auth) -> dict[str, str]:
    return auth(*ADMIN, sub="beheer")


def reindex(client: Any, auth: Auth, sid: str) -> Any:
    return client.post("/search/v1/reindex", json={"source_id": sid}, headers=idem(admin(auth)))


def worker(client: Any, fake_hub: FakeHub, **overrides: Any) -> Worker:
    settings = client.app.state.settings
    if overrides:
        from dataclasses import replace

        settings = replace(settings, **overrides)
    return Worker(settings, transport=fake_hub.transport)


def run_ingest(w: Worker, max_rounds: int = 50) -> None:
    """Draait de worker-stap tot er geen wachtende of lopende ingest-run meer is."""
    for _ in range(max_rounds):
        w.ingest_step()
        with w.db.sessions() as s:
            busy = s.scalar(
                select(IndexRun.id).where(IndexRun.kind == "ingest", IndexRun.status.in_(("queued", "running")))
            )
        if busy is None:
            return
    raise AssertionError("ingest-run bleef lopen")


def runs(client: Any, auth: Auth, sid: str, sub: str = "user-a", *roles: str) -> dict[str, Any]:
    r = client.get(f"/search/v1/sources/{sid}/runs", headers=auth(*(roles or ("viewer",)), sub=sub))
    assert r.status_code == 200, r.text
    return r.json()


def chunk_ids(client: Any, sid: str) -> dict[str, set[str]]:
    with client.app.state.db.sessions() as s:
        rows = s.execute(
            select(DocumentRef.external_id, Chunk.id)
            .join(Chunk, Chunk.document_id == DocumentRef.id)
            .where(DocumentRef.source_id == uuid.UUID(sid))
        ).all()
    out: dict[str, set[str]] = {}
    for ext, cid in rows:
        out.setdefault(ext, set()).add(str(cid))
    return out


def sha256_tree(root: Path) -> dict[str, str]:
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def active_source(client: Any, auth: Auth, path: Path, **kw: Any) -> str:
    scopes = kw.pop("scopes", None)
    src = make_source(client, auth, str(path), **kw)
    r = consent(client, auth, src["id"], scopes=scopes)
    assert r.status_code == 200, r.text
    return str(src["id"])


# ------------------------------------------------------------------ positief: drie bestanden, herhaling, wijzigen, weg
def test_three_files_become_documents_and_changes_are_incremental(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    (shares.a / "brief.txt").write_text("Brief aan de gemeente over de dakkapel.", encoding="utf-8")
    sid = active_source(client, auth, shares.a)
    w = worker(client, fake_hub)

    r = reindex(client, auth, sid)
    assert r.status_code == 202, r.text
    assert r.json()["run"]["status"] == "queued" and r.json()["run"]["kind"] == "ingest" and r.json()["nieuw"] is True
    run_ingest(w)

    st = runs(client, auth, sid)
    last = st["laatste_indexrun"]
    assert last is not None and last["status"] == "succeeded", last
    assert last["counts"]["documenten_nieuw"] == 3 and last["counts"]["fragmenten_nieuw"] >= 3
    with client.app.state.db.sessions() as s:
        assert counts(s, sid)["documenten"] == 3
        names = sorted(s.scalars(select(DocumentRef.title).where(DocumentRef.source_id == uuid.UUID(sid))))
    assert names == ["brief.txt", "notities.md", "offerte.txt"]
    for q, title in (("verbouwing", "offerte.txt"), ("appels", "notities.md"), ("dakkapel", "brief.txt")):
        items = search(client, auth, q, "user-a")["items"]
        assert [i["titel"] for i in items] == [title], (q, items)
    # de zoekroute meldt de ingest niet langer als onbeschikbaar voor bestanden
    assert search(client, auth, "appels", "user-a")["capabilities"]["ingest"].startswith("beschikbaar voor files")

    # tweede run zonder wijzigingen: nul nieuwe fragmenten, dezelfde chunks
    before_ids = chunk_ids(client, sid)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(w)
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last["status"] == "succeeded"
    assert last["counts"]["fragmenten_nieuw"] == 0 and last["counts"]["documenten_ongewijzigd"] == 3
    assert chunk_ids(client, sid) == before_ids

    # gewijzigd bestand: alleen dat document vernieuwd
    notities = shares.a / "notities.md"
    notities.write_text("Boodschappen: bananen en druiven, en nog wat extra tekst.", encoding="utf-8")
    os.utime(notities, ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(w)
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last["counts"]["documenten_gewijzigd"] == 1 and last["counts"]["documenten_ongewijzigd"] == 2
    after_ids = chunk_ids(client, sid)
    for ext, ids in before_ids.items():
        if ext == str(notities):
            assert after_ids[ext].isdisjoint(ids)
        else:
            assert after_ids[ext] == ids, ext
    assert [i["titel"] for i in search(client, auth, "bananen", "user-a")["items"]] == ["notities.md"]
    assert search(client, auth, "appels", "user-a")["items"] == []

    # verwijderd bestand: fragmenten weg; de overige bestanden op schijf byte-gelijk (sha256 vóór en na)
    (shares.a / "brief.txt").unlink()
    disk_before = sha256_tree(shares.root)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(w)
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last["counts"]["documenten_verwijderd"] == 1
    assert str(shares.a / "brief.txt") not in chunk_ids(client, sid)
    assert search(client, auth, "dakkapel", "user-a")["items"] == []
    with client.app.state.db.sessions() as s:
        assert counts(s, sid)["documenten"] == 2
    assert sha256_tree(shares.root) == disk_before


# ------------------------------------------------------------------ negatief: symlinks en niet-geselecteerde share
def test_symlinks_and_unselected_share_are_never_read_or_sent_to_the_hub(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub, tmp_path: Path
) -> None:
    client = paired_client
    outside = tmp_path / "buiten-de-leeswortel.txt"
    outside.write_text("buitengeheim wachtwoordkluis", encoding="utf-8")
    os.symlink(outside, shares.a / "link-naar-buiten.txt")
    before = shares.checksums()

    # B bestaat als share maar is niet voor de bron geselecteerd (ADR-0004: selectie = allowed_paths van de bron)
    sid = active_source(client, auth, shares.a)
    draft_b = make_source(client, auth, str(shares.b), name="B (geen toestemming)")
    r = reindex(client, auth, draft_b["id"])
    assert r.status_code == 409 and r.json()["code"] == "geen_toestemming"
    assert reindex(client, auth, sid).status_code == 202
    w = worker(client, fake_hub)
    run_ingest(w)

    with client.app.state.db.sessions() as s:
        ext_ids = list(s.scalars(select(DocumentRef.external_id)))
        texts = " ".join(s.scalars(select(Chunk.text)))
        assert counts(s, draft_b["id"])["documenten"] == 0
    assert sorted(ext_ids) == sorted([str(shares.a / "notities.md"), str(shares.a / "werk" / "offerte.txt")])
    for needle in ("dagboek", "buitengeheim", "GEHEIM-SLEUTEL", "BEGIN PRIVATE KEY", "oude kopie"):
        assert needle not in texts
    for q in ("dagboek", "buitengeheim"):
        assert search(client, auth, q, "user-a")["items"] == []
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last["counts"]["overgeslagen"].get("symlink", 0) >= 3  # twee naar B, één naar buiten de leeswortel

    # Hub-simulator: alleen Hub-verkeer, nooit fragmenttekst, bestandsnamen of paden
    w.push_step()
    assert {r["host"] for r in fake_hub.all_requests} == {"hub.test"}
    wire = json.dumps(fake_hub.all_requests)
    for needle in ("Boodschappen", "verbouwing", "dagboek", "buitengeheim", "notities.md", str(shares.root)):
        assert needle not in wire
    assert shares.checksums() == before


def test_reindex_refused_without_consent_paused_or_without_adapter(
    paired_client: Any, auth: Auth, shares: Shares, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = paired_client
    draft = make_source(client, auth, str(shares.a))
    r = reindex(client, auth, draft["id"])
    assert r.status_code == 409 and r.json()["code"] == "geen_toestemming"
    assert consent(client, auth, draft["id"]).status_code == 200
    assert client.post(f"/search/v1/sources/{draft['id']}/pause", headers=idem(admin(auth))).status_code == 200
    r = reindex(client, auth, draft["id"])
    assert r.status_code == 409 and r.json()["code"] == "geen_toestemming"
    # niet-beheerder mag geen ingest starten
    r = client.post("/search/v1/reindex", json={"source_id": draft["id"]}, headers=idem(auth("viewer", sub="user-a")))
    assert r.status_code == 403
    # bronsoort zonder adapter (sinds S-P5-12 heeft elke soort er een; hier een uitgezette): eerlijk 501, geen run
    monkeypatch.setitem(ingest.ADAPTERS, "jellyfin", None)
    body = {"kind": "jellyfin", "name": "Films", "base_url": "http://jellyfin.test:8096", "owner_sub": "user-a"}
    r = client.post("/search/v1/sources", json=body, headers=idem(admin(auth)))
    assert r.status_code == 201, r.text
    imm = r.json()["id"]
    assert consent(client, auth, imm, scopes=["metadata.read"]).status_code == 200
    r = reindex(client, auth, imm)
    assert r.status_code == 501 and r.json()["code"] == "capability_unavailable"
    assert r.json()["details"]["capability"] == "search.ingest.jellyfin"
    with client.app.state.db.sessions() as s:
        assert s.scalar(select(IndexRun.id).where(IndexRun.kind == "ingest")) is None


# ------------------------------------------------------------------ toestemming weg tijdens een run
def test_consent_revoked_during_run_stops_run_and_leaves_no_fragments(
    app_factory: Callable[..., Any], auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    from tests.conftest import pair

    client = app_factory()
    pair(client, fake_hub)
    sid = active_source(client, auth, shares.a)
    w = worker(client, fake_hub, ingest_batch_files=1, ingest_step_budget_s=0.0)
    assert reindex(client, auth, sid).status_code == 202
    w.ingest_step()  # één batch van één bestand
    with client.app.state.db.sessions() as s:
        assert counts(s, sid)["chunks"] >= 1
        run = s.scalars(select(IndexRun).where(IndexRun.kind == "ingest")).one()
        assert run.status == "running"
    r = client.post(
        f"/search/v1/sources/{sid}/revoke", json={"reden": "test"}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200, r.text
    w.ingest_step()
    with client.app.state.db.sessions() as s:
        run = s.scalars(select(IndexRun).where(IndexRun.kind == "ingest")).one()
        assert run.status == "failed" and run.error_code == "geen_toestemming"
        assert counts(s, sid) == {"documenten": 0, "chunks": 0, "embeddings": 0, "transcripten": 0}


def test_ingest_itself_purges_when_consent_disappears_between_batches(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    """Zonder de intrekroute (die zelf al opschoont): de controle per batch moet zelf stoppen en opschonen."""
    client = paired_client
    sid = active_source(client, auth, shares.a)
    w = worker(client, fake_hub, ingest_batch_files=1, ingest_step_budget_s=0.0)
    assert reindex(client, auth, sid).status_code == 202
    w.ingest_step()
    with client.app.state.db.sessions() as s:
        assert counts(s, sid)["chunks"] >= 1
        s.execute(
            update(PrivacyConsent)
            .where(PrivacyConsent.source_id == uuid.UUID(sid))
            .values(revoked_at=PrivacyConsent.granted_at, revoked_by="test", revoke_reason="test")
        )
        s.commit()
    w.ingest_step()
    with client.app.state.db.sessions() as s:
        ingest_run = s.scalars(select(IndexRun).where(IndexRun.kind == "ingest")).one()
        assert ingest_run.status == "failed" and ingest_run.error_code == "geen_toestemming"
        purge = s.scalars(select(IndexRun).where(IndexRun.kind == "purge")).one()
        assert purge.status == "succeeded" and purge.counts["reden"] == "toestemming_weg_tijdens_ingest"
        assert counts(s, sid) == {"documenten": 0, "chunks": 0, "embeddings": 0, "transcripten": 0}


# ------------------------------------------------------------------ redactie, overslaan, alleen-lezen
def test_secrets_are_redacted_before_they_reach_chunk_text(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    (shares.a / "config-notitie.txt").write_text(
        "Router instellen.\npassword=Hunter2Zomer!\napi_key: zk_live_9f8e7d6c5b4a\n"
        'json: {"wachtwoord": "kaas123"}\nAuthorization: Bearer abc.def-ghi\nverder gewone tekst over de router.\n',
        encoding="utf-8",
    )
    sid = active_source(client, auth, shares.a)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub))
    with client.app.state.db.sessions() as s:
        texts = " ".join(s.scalars(select(Chunk.text).where(Chunk.source_id == uuid.UUID(sid))))
    for secret in ("Hunter2Zomer!", "zk_live_9f8e7d6c5b4a", "kaas123", "abc.def-ghi"):
        assert secret not in texts, secret
    assert "password=***" in texts and "gewone tekst over de router" in texts
    assert [i["titel"] for i in search(client, auth, "router", "user-a")["items"]] == ["config-notitie.txt"]


def test_binary_and_large_files_are_skipped_with_reason_names_only_for_owner(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    (shares.a / "foto.jpg").write_bytes(b"\xff\xd8\xff\x00\x10JFIF\x00" * 10)
    (shares.a / "groot.txt").write_text("woord " * 400, encoding="utf-8")
    (shares.a / "latin1.txt").write_bytes("caf\xe9".encode("latin-1"))
    sid = active_source(client, auth, shares.a)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub, ingest_max_file_bytes=1000))
    owner_view = runs(client, auth, sid)["laatste_indexrun"]
    assert owner_view["status"] == "succeeded"
    assert owner_view["counts"]["overgeslagen"]["binair"] == 1
    assert owner_view["counts"]["overgeslagen"]["te_groot"] == 1
    assert owner_view["counts"]["overgeslagen"]["geen_tekst"] == 1
    failed = {f["pad"]: f["reden"] for f in owner_view["mislukte_bestanden"]}
    assert failed["documenten/foto.jpg"] == "binair" and failed["documenten/groot.txt"] == "te_groot"
    # een beheerder ziet tellingen, geen bestandsnamen (ADR-0003 punt 5)
    admin_view = runs(client, auth, sid, "beheer", "admin")["laatste_indexrun"]
    assert admin_view["mislukte_bestanden"] == [] and admin_view["mislukte_bestanden_verborgen"] is True
    assert admin_view["counts"]["overgeslagen"]["binair"] == 1
    # ook via de connector (naar de Hub) gaan geen bestandsnamen mee
    with client.app.state.db.sessions() as s:
        run_id = s.scalars(select(IndexRun.id).where(IndexRun.kind == "ingest")).one()
    from search_ai.search.service import run_dict

    with client.app.state.db.sessions() as s:
        assert "foto.jpg" not in json.dumps(run_dict(s.get(IndexRun, run_id)))


def test_run_fails_without_reading_when_mount_is_not_readonly(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    sid = active_source(client, auth, shares.a)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub, require_readonly_mounts=True))
    last = runs(client, auth, sid)["laatste_indexrun"]
    assert last["status"] == "failed" and last["error_code"] == "niet_alleen_lezen"
    with client.app.state.db.sessions() as s:
        assert counts(s, sid)["documenten"] == 0


def test_metadata_scope_only_indexes_no_content(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    sid = active_source(client, auth, shares.a, scopes=["metadata.read"])
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub))
    with client.app.state.db.sessions() as s:
        c = counts(s, sid)
        shas = list(s.scalars(select(DocumentRef.content_sha256).where(DocumentRef.source_id == uuid.UUID(sid))))
    assert c["documenten"] == 2 and c["chunks"] == 0 and shas == [None, None]


# ------------------------------------------------------------------ gelijktijdige verzoeken
def test_two_concurrent_requests_give_one_run(
    paired_client: Any, auth: Auth, shares: Shares, database_url: str
) -> None:
    client = paired_client
    sid = active_source(client, auth, shares.a)
    results: list[Any] = []

    def call() -> None:
        results.append(reindex(client, auth, sid))

    # Houd de bronrij vast in een eigen transactie, zodat beide verzoeken zeker tegelijk binnen zijn.
    eng = create_engine(database_url)
    with eng.connect() as conn:
        tx = conn.begin()
        conn.execute(text("SELECT id FROM index_source WHERE id = :id FOR UPDATE"), {"id": sid})
        threads = [threading.Thread(target=call) for _ in range(2)]
        for t in threads:
            t.start()
        time.sleep(1.0)
        tx.commit()
        for t in threads:
            t.join(timeout=30)
    eng.dispose()
    assert len(results) == 2 and all(r.status_code == 202 for r in results), [r.text for r in results]
    ids = {r.json()["run"]["id"] for r in results}
    assert len(ids) == 1
    assert sorted(r.json()["nieuw"] for r in results) == [False, True]
    with client.app.state.db.sessions() as s:
        assert len(list(s.scalars(select(IndexRun.id).where(IndexRun.kind == "ingest")))) == 1


# ------------------------------------------------------------------ acceptatie B07-002
def test_removed_source_removes_linked_embeddings_without_changing_originals(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    sid = active_source(client, auth, shares.a)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub))
    # Embeddings maakt alleen het optionele lokale model (standaard uit, BG-06 open). Hier gesimuleerd per echte chunk.
    with client.app.state.db.sessions() as s:
        for ch in s.scalars(select(Chunk).where(Chunk.source_id == uuid.UUID(sid))):
            s.add(
                Embedding(
                    chunk_id=ch.id,
                    source_id=ch.source_id,
                    model_name="test-simulatie",
                    model_version="0",
                    dimension=3,
                    vector=[0.1, 0.2, 0.3],
                )
            )
        s.commit()
        assert counts(s, sid)["embeddings"] >= 2
    before = sha256_tree(shares.root)
    r = client.post(
        f"/search/v1/sources/{sid}/revoke", json={"reden": "weg"}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200 and r.json()["opschonen"]["verification"]["leeg"] is True
    with client.app.state.db.sessions() as s:
        assert counts(s, sid) == {"documenten": 0, "chunks": 0, "embeddings": 0, "transcripten": 0}
        # ook de bestandsnamen in de rundetails van de ingest zijn weg (afgeleide data van de bron)
        details = list(s.scalars(select(IndexRun.error_detail).where(IndexRun.kind == "ingest")))
    assert details == [{}]
    assert sha256_tree(shares.root) == before
