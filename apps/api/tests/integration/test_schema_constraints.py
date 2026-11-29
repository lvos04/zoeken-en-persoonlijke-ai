"""Privacy- en integriteitsregels die de database zelf afdwingt (ook als app-code later fouten maakt)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from search_ai.search.models import (
    Chunk,
    ConnectorPermission,
    DocumentRef,
    Embedding,
    IndexSource,
    PrivacyConsent,
    TranscriptRef,
)
from tests.integration.helpers import simulate_ingest

pytestmark = pytest.mark.integration


@pytest.fixture
def session(clean_db: str) -> Any:
    eng = create_engine(clean_db)
    with Session(eng) as s:
        yield s
    eng.dispose()


def _source(s: Session, **kw: Any) -> IndexSource:
    src = IndexSource(
        kind="files", name="t", owner_sub="u", created_by="t", updated_by="t", allowed_paths=["/bronnen/x"], **kw
    )
    s.add(src)
    s.flush()
    return src


def test_vector_roundtrip_and_dimension_check(session: Session) -> None:
    src = _source(session)
    doc = simulate_ingest(session, src.id, "/bronnen/x/a.txt", ["tekst"], with_embedding=True)
    emb = session.scalars(select(Embedding).where(Embedding.source_id == src.id)).one()
    assert emb.vector == pytest.approx([0.1, 0.2, 0.3]) and emb.dimension == 3
    chunk = session.scalars(select(Chunk).where(Chunk.document_id == doc.id)).one()
    session.add(
        Embedding(chunk_id=chunk.id, source_id=src.id, model_name="m", model_version="1", dimension=4, vector=[1, 2, 3])
    )
    with pytest.raises(IntegrityError, match="dimension_matches"):
        session.flush()
    session.rollback()


def test_external_ai_scope_rejected_by_database(session: Session) -> None:
    src = _source(session)
    c = PrivacyConsent(
        source_id=src.id,
        subject_sub="u",
        purpose="search_index",
        scopes=["metadata.read"],
        snapshot_sha256="0" * 64,
        consent_text_version="v",
        granted_by="u",
    )
    session.add(c)
    session.flush()
    session.add(ConnectorPermission(source_id=src.id, consent_id=c.id, scope="ai.external", granted_by="u"))
    with pytest.raises(IntegrityError, match="ck_connector_permission_scope"):
        session.flush()
    session.rollback()


def test_one_active_consent_per_source(session: Session) -> None:
    src = _source(session)
    for _ in range(2):
        session.add(
            PrivacyConsent(
                source_id=src.id,
                subject_sub="u",
                purpose="search_index",
                scopes=[],
                snapshot_sha256="0" * 64,
                consent_text_version="v",
                granted_by="u",
            )
        )
    with pytest.raises(IntegrityError, match="uq_privacy_consent_active_source"):
        session.flush()
    session.rollback()


def test_kid_never_on_sensitive_source(session: Session) -> None:
    with pytest.raises(IntegrityError, match="kid_not_sensitive"):
        _source(session, kid_allowed=True, classification="sensitive")
    session.rollback()


def test_no_invented_timecodes_half_pair(session: Session) -> None:
    src = _source(session)
    doc = DocumentRef(source_id=src.id, external_id="/bronnen/x/film.mkv", title="film")
    session.add(doc)
    session.flush()
    session.add(Chunk(document_id=doc.id, source_id=src.id, ordinal=0, text="x", text_sha256="0" * 64, start_ms=5))
    with pytest.raises(IntegrityError, match="timecode_pair"):
        session.flush()
    session.rollback()


def test_cascade_removes_all_derived_rows(session: Session) -> None:
    src = _source(session)
    simulate_ingest(session, src.id, "/bronnen/x/a.srt", ["a", "b"], timecodes=[(0, 10), (10, 20)])
    session.delete(session.get(IndexSource, src.id))
    session.commit()
    for model in (DocumentRef, Chunk, Embedding):
        assert session.scalars(select(model).where(model.source_id == src.id)).first() is None
    assert uuid.UUID(str(src.id))


def _doc_with_transcript(s: Session, origin: str = "existing") -> tuple[IndexSource, DocumentRef, TranscriptRef]:
    src = _source(s)
    doc = DocumentRef(source_id=src.id, external_id=f"item/{uuid.uuid4()}", title="film")
    s.add(doc)
    s.flush()
    tr = TranscriptRef(
        document_id=doc.id, source_id=src.id, kind="subtitle", origin=origin, external_ref="ondertitel/2"
    )
    s.add(tr)
    s.flush()
    return src, doc, tr


def test_transcript_origin_machine_translation_allowed_unknown_refused(session: Session) -> None:
    """Δ-ZK-1: 'machine_translation' is een toegestane herkomst; een onbekende waarde weigert de database."""
    _doc_with_transcript(session, "machine_translation")
    session.commit()
    with pytest.raises(IntegrityError, match="ck_transcript_ref_origin"):
        _doc_with_transcript(session, "vertaald")
    session.rollback()


def test_timecode_only_from_a_transcript_of_the_same_document(session: Session) -> None:
    src, doc, tr = _doc_with_transcript(session)
    base = {"document_id": doc.id, "source_id": src.id, "text": "x", "text_sha256": "0" * 64}
    session.add(Chunk(ordinal=0, start_ms=0, end_ms=10, transcript_id=tr.id, **base))
    session.flush()  # volledig paar uit een transcript: toegestaan
    session.add(Chunk(ordinal=1, start_ms=0, end_ms=10, **base))
    with pytest.raises(IntegrityError, match="ck_chunk_transcript_for_timecode"):
        session.flush()  # tijdcode zonder transcript = verzonnen
    session.rollback()

    src, doc, tr = _doc_with_transcript(session)
    session.add(
        Chunk(
            document_id=doc.id,
            source_id=src.id,
            ordinal=0,
            text="x",
            text_sha256="0" * 64,
            start_ms=5,
            transcript_id=tr.id,
        )
    )
    with pytest.raises(IntegrityError, match="timecode_pair"):
        session.flush()  # half paar, ook met transcript
    session.rollback()

    src, doc, _tr = _doc_with_transcript(session)
    _src2, _doc2, other = _doc_with_transcript(session)
    session.add(
        Chunk(
            document_id=doc.id,
            source_id=src.id,
            ordinal=0,
            text="x",
            text_sha256="0" * 64,
            start_ms=0,
            end_ms=1,
            transcript_id=other.id,
        )
    )
    with pytest.raises(IntegrityError, match="fk_chunk_transcript_id_transcript_ref"):
        session.flush()  # transcript van een ander document
    session.rollback()


def test_deleting_a_transcript_removes_its_fragments(session: Session) -> None:
    src, doc, tr = _doc_with_transcript(session)
    session.add(
        Chunk(
            document_id=doc.id,
            source_id=src.id,
            ordinal=0,
            text="x",
            text_sha256="0" * 64,
            start_ms=0,
            end_ms=1,
            transcript_id=tr.id,
        )
    )
    session.commit()
    session.delete(tr)
    session.commit()
    assert session.scalars(select(Chunk).where(Chunk.document_id == doc.id)).first() is None
