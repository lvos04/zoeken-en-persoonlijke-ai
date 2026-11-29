"""B07-003 (deel full-text) en I25-25-03 — paginering over een momentopname en filters (S-P5-13).

Contract §5 "Paginering over een momentopname": elke pagina noemt ``snapshot_id`` en hetzelfde totaal; is de
momentopname niet meer beschikbaar → 409 ``snapshot_changed`` (opnieuw beginnen). De ACL geldt op elke pagina opnieuw,
en elk filter komt bovenop de ACL, nooit in plaats daarvan. Alles tegen tijdelijke mappen, de Hub-simulator en een
lokale PostgreSQL met testdata (Sim-getest).
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import update

from search_ai.search.models import DocumentRef
from tests.conftest import FakeHub, Shares, idem
from tests.integration.helpers import simulate_ingest
from tests.integration.test_b07_001_consent import consent, make_source
from tests.integration.test_b07_002_ingest_files import active_source, reindex, run_ingest, worker

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]
URL = "/search/v1/search"


def get(client: Any, auth: Auth, sub: str, *roles: str, **params: Any) -> Any:
    return client.get(URL, params=params, headers=auth(*(roles or ("viewer",)), sub=sub))


def ok(client: Any, auth: Auth, sub: str, *roles: str, **params: Any) -> dict[str, Any]:
    r = get(client, auth, sub, *roles, **params)
    assert r.status_code == 200, r.text
    return dict(r.json())


def raw_cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps({"k": value}).encode()).rstrip(b"=").decode()


def two_sources(client: Any, auth: Auth, shares: Shares) -> tuple[str, str]:
    """Bron A (eigenaar user-a, 5 treffers op 'keuken') en bron B (eigenaar user-b, 3 treffers)."""
    a = make_source(client, auth, str(shares.a), owner="user-a", name="Bron van A")["id"]
    b = make_source(client, auth, str(shares.b), owner="user-b", name="Geheime bron van B")["id"]
    assert consent(client, auth, a, sub="user-a").status_code == 200
    assert consent(client, auth, b, sub="user-b").status_code == 200
    with client.app.state.db.sessions() as s:
        for i in range(5):
            simulate_ingest(s, a, str(shares.a / f"a-{i}.txt"), [f"keuken plan {i}"], with_embedding=False)
        for i in range(3):
            simulate_ingest(s, b, str(shares.b / f"b-{i}.txt"), [f"keuken geheim {i}"], with_embedding=False)
    return a, b


# ------------------------------------------------------------------ positief: twee pagina's, hetzelfde totaal
def test_pages_share_snapshot_and_total(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    a, _ = two_sources(client, auth, shares)
    p1 = ok(client, auth, "user-a", q="keuken", limit=3)
    assert p1["totaal"] == 5 and len(p1["items"]) == 3 and p1["next_cursor"]
    assert isinstance(p1["snapshot_id"], str) and p1["snapshot_id"]
    p2 = ok(client, auth, "user-a", q="keuken", limit=3, cursor=p1["next_cursor"])
    assert p2["totaal"] == 5 and p2["snapshot_id"] == p1["snapshot_id"]
    assert len(p2["items"]) == 2 and p2["next_cursor"] is None
    ids = [i["chunk_id"] for i in p1["items"] + p2["items"]]
    assert len(set(ids)) == 5 and {i["bron"]["id"] for i in p1["items"] + p2["items"]} == {a}
    # dezelfde vraag opnieuw geeft dezelfde momentopname (deterministisch, niets veranderd)
    assert ok(client, auth, "user-a", q="keuken", limit=3)["snapshot_id"] == p1["snapshot_id"]
    # geen treffers: totaal 0, wel een momentopname, geen cursor
    empty = ok(client, auth, "user-a", q="nergensvoorkomend")
    assert empty["totaal"] == 0 and empty["items"] == [] and empty["next_cursor"] is None and empty["snapshot_id"]


# ------------------------------------------------------------------ negatief: nieuwe run tussen pagina 1 en 2 → 409
def test_new_run_between_pages_gives_409_snapshot_changed(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    for i in range(3):
        (shares.a / f"keuken-{i}.txt").write_text(f"Plan voor de keuken, deel {i}.", encoding="utf-8")
    sid = active_source(client, auth, shares.a)
    w = worker(client, fake_hub)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(w)

    p1 = ok(client, auth, "user-a", q="keuken", limit=1)
    assert p1["totaal"] == 4 and p1["next_cursor"]  # offerte.txt noemt ook de keuken
    # pagina 2 werkt zolang er niets verandert
    assert ok(client, auth, "user-a", q="keuken", limit=1, cursor=p1["next_cursor"])["snapshot_id"] == p1["snapshot_id"]

    (shares.a / "keuken-nieuw.txt").write_text("Nieuwe offerte voor de keuken.", encoding="utf-8")
    assert reindex(client, auth, sid).status_code == 202
    # al een aangevraagde (nog wachtende) run maakt de momentopname ongeldig: de index kan elk moment veranderen
    r = get(client, auth, "user-a", q="keuken", limit=1, cursor=p1["next_cursor"])
    assert r.status_code == 409 and r.json()["code"] == "snapshot_changed", r.text
    run_ingest(w)
    r = get(client, auth, "user-a", q="keuken", limit=1, cursor=p1["next_cursor"])
    assert r.status_code == 409 and r.json()["code"] == "snapshot_changed", r.text
    body = r.json()
    assert body["trace_id"] and body["details"]["snapshot_id"] != p1["snapshot_id"]
    assert "items" not in body  # geen half antwoord
    # opnieuw beginnen: het nieuwe totaal en een nieuwe momentopname
    fresh = ok(client, auth, "user-a", q="keuken", limit=1)
    assert fresh["totaal"] == 5 and fresh["snapshot_id"] == body["details"]["snapshot_id"]


def test_other_query_or_filter_with_same_cursor_gives_409(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    a, _ = two_sources(client, auth, shares)
    p1 = ok(client, auth, "user-a", q="keuken", limit=2)
    for params in ({"q": "plan"}, {"q": "keuken", "source_id": a}, {"q": "keuken", "kind": "files"}):
        r = get(client, auth, "user-a", limit=2, cursor=p1["next_cursor"], **params)
        assert r.status_code == 409 and r.json()["code"] == "snapshot_changed", (params, r.text)


# ------------------------------------------------------------------ negatief: cursor van een andere gebruiker
def test_cursor_of_other_user_returns_nothing_of_that_user(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    _, b = two_sources(client, auth, shares)
    pb = ok(client, auth, "user-b", q="keuken", limit=1)
    assert pb["totaal"] == 3 and pb["next_cursor"]
    for sub in ("user-a", "user-c"):
        r = get(client, auth, sub, q="keuken", limit=1, cursor=pb["next_cursor"])
        assert r.status_code == 409 and r.json()["code"] == "snapshot_changed", r.text
        assert "geheim" not in r.text and b not in r.text and "Geheime bron" not in r.text


def test_acl_is_checked_again_on_every_page(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    a, _ = two_sources(client, auth, shares)
    admin = auth("admin", sub="beheer")
    r = client.post(
        f"/search/v1/sources/{a}/access", json={"principal_type": "role", "principal_id": "viewer"}, headers=idem(admin)
    )
    assert r.status_code == 201, r.text
    p1 = ok(client, auth, "user-c", q="keuken", limit=2)
    assert p1["totaal"] == 5 and p1["next_cursor"]
    assert client.delete(f"/search/v1/sources/{a}/access/{r.json()['id']}", headers=idem(admin)).status_code == 200
    # leesrecht weg tussen pagina 1 en 2: de cursor geeft niets meer van A
    r2 = get(client, auth, "user-c", q="keuken", limit=2, cursor=p1["next_cursor"])
    assert r2.status_code == 409 and r2.json()["code"] == "snapshot_changed"
    assert "keuken plan" not in r2.text
    assert ok(client, auth, "user-c", q="keuken")["totaal"] == 0


# ------------------------------------------------------------------ filters bovenop de ACL
def test_filter_on_source_without_read_right_is_empty_not_403(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    _, b = two_sources(client, auth, shares)
    body = ok(client, auth, "user-a", q="keuken", source_id=b)
    assert body["items"] == [] and body["totaal"] == 0 and body["next_cursor"] is None
    assert "Geheime bron" not in json.dumps(body) and b not in json.dumps(body)
    # eigenaarsfilter op de eigenaar van een onleesbare bron: ook leeg
    assert ok(client, auth, "user-a", q="keuken", owner_sub="user-b")["totaal"] == 0
    # een onbekende bron-id: ook leeg (geen orakel)
    assert ok(client, auth, "user-a", q="keuken", source_id=str(uuid.uuid4()))["totaal"] == 0


def test_filters_kind_source_period_owner(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    a, b = two_sources(client, auth, shares)
    # user-a krijgt leesrecht op B, zodat de filters iets te kiezen hebben
    r = client.post(
        f"/search/v1/sources/{b}/access",
        json={"principal_type": "user", "principal_id": "user-a"},
        headers=idem(auth("admin", sub="beheer")),
    )
    assert r.status_code == 201, r.text
    with client.app.state.db.sessions() as s:
        s.execute(
            update(DocumentRef)
            .where(DocumentRef.source_id == uuid.UUID(a))
            .values(source_mtime=datetime(2026, 1, 10, tzinfo=UTC))
        )
        s.execute(
            update(DocumentRef)
            .where(DocumentRef.source_id == uuid.UUID(b))
            .values(source_mtime=datetime(2026, 6, 10, tzinfo=UTC))
        )
        s.commit()

    def bronnen(**params: Any) -> tuple[int, set[str]]:
        body = ok(client, auth, "user-a", q="keuken", limit=100, **params)
        return body["totaal"], {i["bron"]["id"] for i in body["items"]}

    assert bronnen() == (8, {a, b})
    assert bronnen(source_id=b) == (3, {b})
    assert bronnen(kind="files") == (8, {a, b})
    assert bronnen(kind="immich") == (0, set())
    assert bronnen(owner_sub="user-a") == (5, {a})
    assert bronnen(owner_sub="user-b") == (3, {b})
    assert bronnen(changed_after="2026-03-01T00:00:00Z") == (3, {b})
    assert bronnen(changed_before="2026-03-01T00:00:00Z") == (5, {a})
    assert bronnen(changed_after="2026-01-10T00:00:00Z", changed_before="2026-01-11T00:00:00+01:00") == (5, {a})
    assert bronnen(changed_after="2026-07-01T00:00:00Z") == (0, set())
    # periode zonder bekende wijzigingsdatum: document valt buiten de periode (nooit verzinnen)
    with client.app.state.db.sessions() as s:
        simulate_ingest(s, a, str(shares.a / "zonder-datum.txt"), ["keuken zonder datum"], with_embedding=False)
    assert bronnen() == (9, {a, b})
    assert bronnen(changed_before="2030-01-01T00:00:00Z") == (8, {a, b})
    # filters vervangen de ACL nooit: user-c ziet met elk filter niets
    for params in ({}, {"source_id": a}, {"owner_sub": "user-a"}, {"changed_after": "2000-01-01T00:00:00Z"}):
        assert ok(client, auth, "user-c", q="keuken", **params)["totaal"] == 0, params


@pytest.mark.parametrize(
    ("params", "veld"),
    [
        ({"changed_after": "2026-01-01T00:00:00"}, "changed_after"),  # zonder tijdzone
        ({"changed_after": "gisteren"}, "changed_after"),
        ({"changed_after": "2026-02-01T00:00:00Z", "changed_before": "2026-01-01T00:00:00Z"}, "changed_before"),
        ({"owner_sub": "   "}, "owner_sub"),
        ({"owner_sub": "x" * 201}, "owner_sub"),
    ],
)
def test_invalid_filters_give_422(paired_client: Any, auth: Auth, params: dict[str, str], veld: str) -> None:
    r = get(paired_client, auth, "user-a", q="keuken", **params)
    assert r.status_code == 422 and r.json()["code"] == "validation_error", r.text
    assert veld in json.dumps(r.json()["details"])


# ------------------------------------------------------------------ resultaatvelden voor het scherm "Zoekresultaat"
def test_result_fields_fragment_source_indexed_and_why(
    paired_client: Any, auth: Auth, shares: Shares, fake_hub: FakeHub
) -> None:
    client = paired_client
    (shares.a / "keuken.txt").write_text("Plan voor de keuken.", encoding="utf-8")
    sid = active_source(client, auth, shares.a)
    run_ingest_now = worker(client, fake_hub)
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(run_ingest_now)
    r = client.post(
        f"/search/v1/sources/{sid}/access",
        json={"principal_type": "role", "principal_id": "viewer"},
        headers=idem(auth("admin", sub="beheer")),
    )
    assert r.status_code == 201, r.text

    own = ok(client, auth, "user-a", q="keuken")
    other = ok(client, auth, "user-c", q="keuken")
    assert own["fragment_markering"] == {"start": "«", "eind": "»"}
    for body, reden in ((own, "eigen_bron"), (other, "leesrecht")):
        assert body["items"], body
        for item in body["items"]:
            assert "«keuken»" in item["fragment"].lower()
            assert item["bron"] == {"id": sid, "naam": "Documenten", "soort": "files"}
            assert datetime.fromisoformat(item["laatst_geindexeerd"]).tzinfo is not None
            assert item["laatst_geindexeerd"].endswith("Z")
            assert item["zichtbaar_omdat"]["reden"] == reden and item["zichtbaar_omdat"]["uitleg_nl"]


# ------------------------------------------------------------------ V-050: kapotte cursor of leeg snapshot_id
@pytest.mark.parametrize(
    "cursor",
    [
        "!!!geen-base64",
        raw_cursor(5),  # oude offset-cursor zonder momentopname
        raw_cursor({"o": 1, "s": ""}),  # leeg snapshot_id
        raw_cursor({"o": 1}),
        raw_cursor({"s": "abc"}),
        raw_cursor({"o": True, "s": "abc"}),
        raw_cursor({"o": -1, "s": "abc"}),
        raw_cursor({"o": 10_001, "s": "abc"}),
        raw_cursor({"o": 1, "s": 123}),
        raw_cursor({"o": 1, "s": "x" * 65}),
        raw_cursor({"o": 1, "s": "abc", "extra": 1}),
        raw_cursor(None),
    ],
)
def test_broken_cursor_gives_422_not_500(paired_client: Any, auth: Auth, shares: Shares, cursor: str) -> None:
    r = get(paired_client, auth, "user-a", q="keuken", cursor=cursor)
    assert r.status_code == 422 and r.json()["code"] == "validation_error", r.text
    assert r.json()["details"]["fouten"][0]["veld"] == "cursor"


def test_empty_cursor_is_first_page(paired_client: Any, auth: Auth, shares: Shares) -> None:
    client = paired_client
    two_sources(client, auth, shares)
    body = ok(client, auth, "user-a", q="keuken", limit=2, cursor="")
    assert body["totaal"] == 5 and len(body["items"]) == 2
