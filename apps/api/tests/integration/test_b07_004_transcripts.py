"""B07-004 / C1.3-ZPA-14 (Δ-ZK-1) — ondertitels met tijdcodes en herkomst "machinevertaling" (S-P5-16).

Draait tegen de simulator ``tests/e2e/sim_jellyfin.py`` (routes en vorm uit de vastgelegde OpenAPI van Jelly Leon
12.4.0) op een eigen poort van 127.0.0.1. Nooit een echte Jellyfin-, Jelly Leon- of Emby-server.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select

from search_ai.search import fulltext
from search_ai.search.ingest import chunk_cues, jellyfin
from search_ai.search.models import TRANSCRIPT_ORIGINS, Chunk, DocumentRef, TranscriptRef
from tests.conftest import FakeHub
from tests.integration import test_b07_002_ingest_jellyfin as jfmod
from tests.integration.test_b07_001_consent import search
from tests.integration.test_review_p0_qa import _all_rows_as_text

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]
# fixtures en hulpfuncties van de Jellyfin-adaptertests (zelfde simulator, zelfde bron)
client, jf, ingest, item, jf_source, sim_jellyfin = (
    jfmod.client,
    jfmod.jf,
    jfmod.ingest,
    jfmod.item,
    jfmod.jf_source,
    jfmod.sim_jellyfin,
)
BOTH = ("metadata.read", "transcripts.read")
cue, stream = sim_jellyfin.cue, sim_jellyfin.subtitle_stream
VIDEO = {"Type": "Video", "Index": 0, "Codec": "hevc"}  # zonder videostroom vraagt de adapter geen sporen (V-110)


def library(sim: Any) -> None:
    sim.items = [
        item(
            "m1",
            "Nijntje de film",
            rating="NL-AL",
            MediaStreams=[VIDEO, stream(2, "dut"), stream(3, "eng", text=False)],
        ),
        item("m2", "Bloedbad in de haven", rating="NL-16", MediaStreams=[VIDEO, stream(2, "dut")]),
        item("m3", "Zonder ondertitel", rating="NL-AL", Overview="Onbekende documentaire"),
        item("m4", "Vertaalde film", rating="NL-AL", MediaStreams=[VIDEO, stream(4, "dut", "Machinevertaling")]),
        item("m5", "Ingebedde ondertitel", rating="NL-AL", MediaStreams=[VIDEO, stream(1, "dut", external=False)]),
    ]
    sim.subtitles = {
        ("m1", 2): [cue(1, 2, "Hallo daar", 1), cue(61, 63.5, "<i>de olifantenparade</i> begint", 2)],
        ("m1", 3): [cue(1, 2, "beeldondertitel nooit gelezen")],
        ("m2", 2): [cue(10, 12, "de geheime haven")],
        ("m4", 4): [cue(5, 7.25, "zeemeermin zingt", 1)],
        ("m5", 1): [cue(1, 2, "ingebed nooit gelezen")],
    }


def items(client: Any, auth: Auth, q: str, sub: str = "user-b", *roles: str) -> list[dict[str, Any]]:
    return list(search(client, auth, q, sub, *roles)["items"])


# ------------------------------------------------------------------ positief: zoek moment
def test_subtitle_hit_has_timecode_deeplink_and_origin(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str], clean_db: str
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base, BOTH)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded", last
    assert last["counts"]["ondertitels"] == 3  # m1, m2, m4: alleen externe tekstsporen

    [hit] = items(client, auth, "olifantenparade")
    assert hit["titel"] == "Nijntje de film"
    assert hit["tijdcode"] == {"start_ms": 61_000, "eind_ms": 63_500}  # tijd uit de ondertitel, geen opmaak
    assert hit["deeplink"] == f"{base}/web/#/details?id=m1"  # adres uit de broninstelling
    assert hit["herkomst"] == {
        "soort": "subtitle",
        "waarde": "existing",
        "taal": "dut",
        "machinevertaling": False,
        "label_nl": "Bestaande ondertitel",
    }
    assert "<i>" not in hit["fragment"]

    [mt] = items(client, auth, "zeemeermin")
    assert mt["herkomst"]["waarde"] == "machine_translation" and mt["herkomst"]["machinevertaling"] is True
    assert mt["herkomst"]["label_nl"] == "Machinevertaling"
    assert mt["tijdcode"] == {"start_ms": 5_000, "eind_ms": 7_250}

    # beeld- en ingebedde ondertitels worden nooit opgevraagd of gevonden
    assert items(client, auth, "nooit gelezen") == []
    paths = {r["path"] for r in sim.requests}
    assert "/Videos/m1/m1/Subtitles/3/Stream.json" not in paths
    assert not any(p.startswith("/Videos/m5/") for p in paths)

    # HARDE EIS: alleen leesverzoeken, geen kijkstatus, geen afspeelinformatie; paden komen niet in de database
    assert sim.writes() == []
    assert {r["method"] for r in sim.requests} == {"GET"}
    assert paths <= {
        "/System/Info/Public",
        "/Items",
        "/Videos/m1/m1/Subtitles/2/Stream.json",
        "/Videos/m2/m2/Subtitles/2/Stream.json",
        "/Videos/m4/m4/Subtitles/4/Stream.json",
    }
    for r in sim.requests:
        if r["path"] == "/Items":
            assert "MediaStreams" in r["query"]["fields"] and r["query"]["enableUserData"] == "false"
    dump = "\n".join(_all_rows_as_text(clean_db).values())
    for forbidden in ("/media/films", "PlaybackPositionTicks", "SUBRIP", sim_jellyfin.TEST_KEY):
        assert forbidden not in dump, forbidden

    # nog een run zonder wijziging: niets opnieuw gelezen
    before = len(sim.requests)
    again = ingest(client, auth, fake_hub, sid)
    assert again["counts"]["documenten_ongewijzigd"] == 5 and again["counts"]["fragmenten_nieuw"] == 0
    assert not any(r["path"].startswith("/Videos/") for r in sim.requests[before:])


# ------------------------------------------------------------------ negatief
def test_item_without_subtitle_has_no_timecode_field(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base, BOTH)
    ingest(client, auth, fake_hub, sid)
    [hit] = items(client, auth, "documentaire")
    assert hit["titel"] == "Zonder ondertitel"
    for field in ("tijdcode", "deeplink", "herkomst"):
        assert field not in hit, field
    # ook het metadatafragment van een item mét ondertitel heeft geen tijdcode
    [meta] = items(client, auth, "Nijntje")
    assert "tijdcode" not in meta and "herkomst" not in meta


def test_kid_never_finds_subtitle_of_item_that_is_not_kid_safe(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base, BOTH)
    ingest(client, auth, fake_hub, sid)
    assert [i["titel"] for i in items(client, auth, "geheime", "user-b")] == ["Bloedbad in de haven"]
    assert items(client, auth, "geheime", "kind-1", "kind") == []
    assert items(client, auth, "geheime", "kind-1", "kind", "admin") == []
    assert [i["titel"] for i in items(client, auth, "olifantenparade", "kind-1", "kind")] == ["Nijntje de film"]


def test_without_transcripts_scope_no_subtitle_is_requested_or_indexed(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sid = jf_source(client, auth, base)  # alleen metadata.read
    assert ingest(client, auth, fake_hub, sid)["status"] == "succeeded"
    assert {r["path"] for r in sim.requests} == {"/System/Info/Public", "/Items"}
    assert all("MediaStreams" not in r["query"].get("fields", "") for r in sim.requests)
    assert items(client, auth, "olifantenparade") == []
    with client.app.state.db.sessions() as s:
        assert s.scalar(select(TranscriptRef.id).where(TranscriptRef.source_id == uuid.UUID(sid))) is None
        assert s.scalar(select(Chunk.id).where(Chunk.start_ms.is_not(None))) is None


def test_unreadable_subtitle_keeps_item_and_is_retried_next_run(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sim.subtitle_fault = 500
    sid = jf_source(client, auth, base, BOTH)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded" and last["counts"]["documenten_nieuw"] == 5
    assert last["counts"]["overgeslagen"]["ondertitel_bron_fout"] == 3
    assert items(client, auth, "olifantenparade") == [] and len(items(client, auth, "Nijntje")) == 1
    with client.app.state.db.sessions() as s:
        etag = s.scalar(select(DocumentRef.source_etag).where(DocumentRef.external_id == "item/m1"))
    assert etag is not None and etag.endswith("-onvolledig")

    sim.subtitle_fault = 0
    again = ingest(client, auth, fake_hub, sid)
    assert again["counts"]["documenten_gewijzigd"] == 3  # alleen de items met een gemiste ondertitel
    assert [i["titel"] for i in items(client, auth, "olifantenparade")] == ["Nijntje de film"]


def test_key_refused_on_subtitle_route_stops_asking_and_deletes_nothing(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    sim, base = jf
    library(sim)
    sim.subtitle_fault = 401
    sid = jf_source(client, auth, base, BOTH)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded" and last["counts"]["documenten_nieuw"] == 5
    skipped = last["counts"]["overgeslagen"]
    assert (
        skipped["ondertitel_sleutel_geweigerd"] == 1 and skipped["ondertitel_niet_gevraagd"] == 2
    )  # niet meer gevraagd
    assert sum(r["path"].startswith("/Videos/") for r in sim.requests) == 1


# ------------------------------------------------------------------ eenheden: herkomst, regels, fragmenten
def test_machine_translation_can_never_be_shown_without_label() -> None:
    assert set(fulltext.ORIGIN_LABEL_NL) == set(TRANSCRIPT_ORIGINS)
    view = fulltext.origin_view("subtitle", "machine_translation", "dut")
    assert view["machinevertaling"] is True and view["label_nl"] == "Machinevertaling"
    with pytest.raises(KeyError):
        fulltext.origin_view("subtitle", "vertaald", None)  # onbekend: fout, nooit een resultaat zonder label


def test_marker_only_as_whole_word_in_title() -> None:
    tracks = jellyfin.subtitle_tracks(
        {
            "Path": "/media/films/x.mkv",
            "MediaStreams": [
                {"Type": "Video", "Index": 0},
                stream(1, "dut", "Machinevertaling"),
                stream(2, "dut", "machinevertaling sdh"),
                stream(3, "dut", "Geenmachinevertalingen"),
                stream(4, "dut"),
                {"Type": "Subtitle", "Index": True, "IsExternal": True, "IsTextSubtitleStream": True},
                {"Type": "Audio", "Index": 5, "IsExternal": True, "IsTextSubtitleStream": True},
            ],
        }
    )
    assert [(t["index"], t["herkomst"]) for t in tracks] == [
        (1, "machine_translation"),
        (2, "machine_translation"),
        (3, "existing"),
        (4, "existing"),
    ]


def test_parse_cues_never_invents_or_completes_a_timecode() -> None:
    t = 10_000
    data = {
        "TrackEvents": [
            {"Text": "goed", "StartPositionTicks": 1000 * t, "EndPositionTicks": 2000 * t},
            {"Text": "half", "StartPositionTicks": 1000 * t},
            {"Text": "omgekeerd", "StartPositionTicks": 3000 * t, "EndPositionTicks": 2000 * t},
            {"Text": "bool", "StartPositionTicks": True, "EndPositionTicks": 2000 * t},
            {"Text": "negatief", "StartPositionTicks": -1, "EndPositionTicks": 2000 * t},
            {"Text": "<b>{\\an8}</b>  ", "StartPositionTicks": 0, "EndPositionTicks": t},
            {"StartPositionTicks": 0, "EndPositionTicks": t},
            "geen object",
        ]
    }
    assert jellyfin.parse_cues(data) == ((1000, 2000, "goed"),)
    assert jellyfin.parse_cues({"TrackEvents": "x"}) == () and jellyfin.parse_cues([]) == ()


def test_chunk_cues_keeps_the_times_of_the_cues() -> None:
    cues = ((0, 1000, "aaa"), (1000, 2000, "bbb"), (5000, 6000, "ccc"))
    assert chunk_cues(cues, 7) == [(0, 2000, "aaa bbb"), (5000, 6000, "ccc")]
    assert chunk_cues(cues, 100) == [(0, 6000, "aaa bbb ccc")]
    assert chunk_cues(cues, 100, span_ms=4000) == [(0, 2000, "aaa bbb"), (5000, 6000, "ccc")]  # tijdvenster
    assert chunk_cues((), 7) == []
    with pytest.raises(ValueError):
        chunk_cues(cues, 0)


# ------------------------------------------------------------------ migratie 0005 met data
def test_migration_0005_links_unambiguous_timecodes_and_drops_the_rest() -> None:
    """Op 0004: een fragment met tijdcode wordt aan het enige transcript van zijn document gekoppeld; zonder transcript
    verdwijnt het (met gewiste ETag, zodat de volgende run het document opnieuw leest). Daarna neer en weer op."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from search_ai.config import Settings
    from search_ai.migrations import downgrade, upgrade
    from search_ai.search.models import IndexSource
    from tests.conftest import recreate_database
    from tests.integration.helpers import simulate_ingest

    url = recreate_database("zoek_test_mig0005")
    settings = Settings(database_url=url)
    upgrade(settings, "0004")
    eng = create_engine(url)
    try:
        with Session(eng) as s:
            src = IndexSource(
                kind="files", name="A", owner_sub="u", created_by="t", updated_by="t", allowed_paths=["/b"]
            )
            s.add(src)
            s.flush()
            linked = simulate_ingest(s, src.id, "/b/met.srt", ["met transcript"], timecodes=[(0, 1000)])
            orphan = simulate_ingest(s, src.id, "/b/zonder.txt", ["zonder transcript"], with_embedding=False)
            s.execute(text("UPDATE document_ref SET source_etag = 'x'"))
            s.execute(text("UPDATE chunk SET start_ms = 5, end_ms = 6 WHERE document_id = :d"), {"d": orphan.id})
            s.commit()
            linked_id, orphan_id, src_id = linked.id, orphan.id, src.id
        upgrade(settings)
        with eng.connect() as c:
            rows = c.execute(text("SELECT document_id, transcript_id FROM chunk")).all()
            assert [r.document_id for r in rows] == [linked_id] and rows[0].transcript_id is not None
            etags = {r.id: r.source_etag for r in c.execute(text("SELECT id, source_etag FROM document_ref"))}
            assert etags == {linked_id: "x", orphan_id: None}
            c.execute(
                text(
                    "INSERT INTO transcript_ref (id, document_id, source_id, kind, origin, external_ref, has_timecodes,"
                    " created_at) VALUES (gen_random_uuid(), :d, :s, 'subtitle', 'machine_translation', 'mt', true, now())"
                ),
                {"d": orphan_id, "s": src_id},
            )
            c.commit()
        downgrade(settings, "0004")  # machinevertaling kent 0004 niet: weg, met gewiste ETag
        with eng.connect() as c:
            assert c.execute(text("SELECT origin FROM transcript_ref")).scalars().all() == ["existing"]
            assert c.execute(text("SELECT count(*) FROM chunk")).scalar() == 1
        upgrade(settings)
    finally:
        eng.dispose()


# ------------------------------------------------------------------ V-110: geen route die de server laat analyseren
def test_strm_or_video_without_video_stream_never_gets_a_subtitle_request(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    """De ondertitelroute probet (FullRefresh) bij een .strm of een video zonder videostroom: dan niets vragen."""
    sim, base = jf
    sub = [stream(2, "dut")]
    sim.items = [
        item("s1", "Snelkoppeling", rating="NL-AL", Path="/media/films/link.STRM", MediaStreams=[VIDEO, *sub]),
        item("s2", "Nooit geanalyseerd", rating="NL-AL", MediaStreams=[*sub]),  # geen videostroom
        item("s3", "Zonder pad", rating="NL-AL", Path=None, MediaStreams=[VIDEO, *sub]),
    ]
    sim.subtitles = {(i, 2): [cue(1, 2, "probe nooit")] for i in ("s1", "s2", "s3")}
    sid = jf_source(client, auth, base, BOTH)
    last = ingest(client, auth, fake_hub, sid)
    assert last["status"] == "succeeded" and last["counts"]["documenten_nieuw"] == 3
    assert not [r for r in sim.requests if r["path"].startswith("/Videos/")]
    assert all("Path" in r["query"]["fields"] for r in sim.requests if r["path"] == "/Items")
    assert items(client, auth, "probe") == [] and len(items(client, auth, "Snelkoppeling")) == 1
    assert sim.writes() == []
    for row in sim.items:
        assert jellyfin.subtitle_tracks(row) == []


# ------------------------------------------------------------------ R-TECH-1: neer/op en een nieuwe run zetten alles terug
def three_tracks(sim: Any) -> None:
    sim.items = [
        item(
            "m1",
            "Film met drie sporen",
            rating="NL-AL",
            MediaStreams=[
                VIDEO,
                stream(2, "dut"),
                stream(3, "eng"),
                stream(4, "dut", "Machinevertaling"),
            ],
        )
    ]
    sim.subtitles = {
        ("m1", 2): [cue(1, 2, "olifantenparade")],
        ("m1", 3): [cue(3, 4, "elephantparade")],
        ("m1", 4): [cue(5, 6, "zeemeermin")],
    }


def test_down_up_then_reindex_restores_all_subtitles(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str], clean_db: str
) -> None:
    from search_ai.config import Settings
    from search_ai.migrations import downgrade, upgrade

    sim, base = jf
    three_tracks(sim)
    sid = jf_source(client, auth, base, BOTH)
    ingest(client, auth, fake_hub, sid)
    want = {"olifantenparade": "existing", "elephantparade": "existing", "zeemeermin": "machine_translation"}
    assert {q: [h["herkomst"]["waarde"] for h in items(client, auth, q)] for q in want} == {
        q: [o] for q, o in want.items()
    }
    settings = Settings(database_url=clean_db)
    downgrade(settings, "0004")
    upgrade(settings)
    again = ingest(client, auth, fake_hub, sid)
    assert again["status"] == "succeeded", again
    assert {q: [h["herkomst"]["waarde"] for h in items(client, auth, q)] for q in want} == {
        q: [o] for q, o in want.items()
    }


# ------------------------------------------------------------------ R-TECH-2: vraag-en-antwoord houdt het label
def test_qa_passage_from_machine_translation_keeps_label(
    client: Any, auth: Auth, fake_hub: FakeHub, jf: tuple[Any, str]
) -> None:
    from tests.integration.test_b07_005_qa import ok

    sim, base = jf
    three_tracks(sim)
    sid = jf_source(client, auth, base, BOTH)
    ingest(client, auth, fake_hub, sid)
    [p] = ok(client, auth, "zeemeermin", "user-b")["passages"]
    assert p["tijdcode"] == {"start_ms": 5000, "eind_ms": 6000}
    assert p["herkomst"]["label_nl"] == "Machinevertaling" and p["herkomst"]["machinevertaling"] is True
    assert p["deeplink"] == f"{base}/web/#/details?id=m1"
