"""Ingest-runs (B07-002, ADR-0018): aanvragen via de API, uitvoeren in de worker in kleine, hervatbare batches.

Vergrendeling, altijd in deze volgorde (zo kan een intrekking nooit met een batch vastlopen):
1. de bronrij (API: ``FOR UPDATE``; worker: ``FOR SHARE``): een intrekking wacht tot de batch klaar is en ruimt
   daarna alles op; de volgende batch ziet dat de toestemming weg is;
2. de run (``FOR UPDATE SKIP LOCKED``): hooguit één uitvoerder per run.
Per bron bestaat hooguit één wachtende of lopende ingest-run; een tweede verzoek krijgt die run terug.
"""

from __future__ import annotations

import copy
import hashlib
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from ... import audit
from ...config import Settings
from ...redact import redact_document_text, redact_log_text
from ...security.auth import Principal
from ...timeutil import utcnow
from .. import service
from ..models import Chunk, DocumentRef, Embedding, IndexRun, IndexSource, TranscriptRef
from . import ADAPTERS, PROBLEM_TEXT_NL, Adapter, Candidate, Skipped, chunk_cues, chunk_lines, chunk_text

ACTIVE = ("queued", "running")
MAX_LISTED = 200  # hooguit zoveel overgeslagen bestanden met naam per run (tellers blijven volledig)


def active_run(session: Session, source_id: uuid.UUID) -> IndexRun | None:
    return session.scalars(
        select(IndexRun)
        .where(IndexRun.source_id == source_id, IndexRun.kind == "ingest", IndexRun.status.in_(ACTIVE))
        .order_by(IndexRun.created_at)
    ).first()


def request_run(session: Session, principal: Principal, src: IndexSource, trace: str) -> tuple[IndexRun, bool]:
    """Nieuwe run in de wachtrij, of de lopende run van deze bron. De aanroeper heeft de bronrij vergrendeld."""
    existing = active_run(session, src.id)
    if existing is not None:
        return existing, False
    run = IndexRun(
        id=uuid.uuid4(),
        source_id=src.id,
        kind="ingest",
        status="queued",
        counts={},
        verification={},
        error_detail={},
        triggered_by=principal.audit_id,
        trace_id=uuid.UUID(trace),
    )
    session.add(run)
    audit.record(
        session,
        domain="search",
        action="index.requested",
        entity_type="index_source",
        entity_id=str(src.id),
        principal=principal,
        trace_id=trace,
        message_nl=f"Indexeren van bron '{src.name}' aangevraagd.",
        details={"index_run": str(run.id)},
    )
    return run, True


def _empty_counts() -> dict[str, Any]:
    return {
        "bestanden_gezien": 0,
        "documenten_nieuw": 0,
        "documenten_gewijzigd": 0,
        "documenten_ongewijzigd": 0,
        "documenten_verwijderd": 0,
        "fragmenten_nieuw": 0,
        "overgeslagen": {},
        "batches": 0,
    }


def _stop_reason(session: Session, src: IndexSource) -> tuple[str, bool] | None:
    """(foutcode, opschonen?) als de run nu moet stoppen; None als hij door mag."""
    consent = service.active_consent(session, src.id)
    if consent is None or (consent.expires_at is not None and consent.expires_at <= utcnow()):
        return "geen_toestemming", True  # ADR-0005: zonder toestemming geen afgeleide data
    if src.status != "active":
        return "bron_niet_actief", False  # gepauzeerd: niet verder indexeren, index blijft (pauze ≠ intrekken)
    return None


def _finish(run: IndexRun, status: str, code: str | None = None) -> None:
    run.status = status
    run.error_code = code
    run.finished_at = utcnow()


def _drop_documents(session: Session, doc_ids: list[uuid.UUID]) -> None:
    if not doc_ids:
        return
    session.execute(
        delete(Embedding).where(Embedding.chunk_id.in_(select(Chunk.id).where(Chunk.document_id.in_(doc_ids))))
    )
    session.execute(delete(Chunk).where(Chunk.document_id.in_(doc_ids)))
    session.execute(delete(TranscriptRef).where(TranscriptRef.document_id.in_(doc_ids)))
    session.execute(delete(DocumentRef).where(DocumentRef.id.in_(doc_ids)))


def _index_one(
    session: Session,
    settings: Settings,
    src: IndexSource,
    run: IndexRun,
    adapter: Adapter,
    cand: Candidate,
    read_content: bool,
    counts: dict[str, Any],
    skipped: list[dict[str, str]],
    read_transcripts: bool = False,
) -> None:
    counts["bestanden_gezien"] += 1
    now = utcnow()
    doc = session.scalars(
        select(DocumentRef).where(DocumentRef.source_id == src.id, DocumentRef.external_id == cand.key)
    ).first()
    # ETag gelijk en (bij inhoud) al een hash: niet opnieuw lezen
    if doc is not None and doc.source_etag == cand.etag and (doc.content_sha256 is not None) == read_content:
        doc.indexed_at = now
        counts["documenten_ongewijzigd"] += 1
        return
    try:
        item = adapter.load(cand, read_content=read_content)
    except Skipped as exc:
        counts["overgeslagen"][exc.reason] = counts["overgeslagen"].get(exc.reason, 0) + 1
        if len(skipped) < MAX_LISTED:
            skipped.append({"pad": cand.label, "reden": exc.reason})
        return  # niet afgestempeld: een eerder document van dit bestand verdwijnt aan het eind van de run
    if (
        doc is not None
        and item.sha256 == doc.content_sha256
        and (item.sha256 is not None) == read_content
        and item.visibility == doc.visibility  # een album dat privé wordt, moet ook privé worden in de index
        and (src.kid_allowed and item.kid_safe) == doc.kid_safe  # een strengere keuring geldt meteen
    ):
        doc.source_etag, doc.source_mtime, doc.indexed_at = item.etag, item.mtime, now  # zelfde inhoud
        counts["documenten_ongewijzigd"] += 1
        return
    if doc is None:
        doc = DocumentRef(id=uuid.uuid4(), source_id=src.id, external_id=item.key, version=1)
        session.add(doc)
        counts["documenten_nieuw"] += 1
    else:
        old = select(Chunk.id).where(Chunk.document_id == doc.id)
        session.execute(delete(Embedding).where(Embedding.chunk_id.in_(old)))
        session.execute(delete(Chunk).where(Chunk.document_id == doc.id))
        session.execute(delete(TranscriptRef).where(TranscriptRef.document_id == doc.id))
        doc.version += 1
        counts["documenten_gewijzigd"] += 1
    doc.title = item.title[:500]
    doc.uri = None  # het containerpad is intern; de Hub toont de bron via zijn eigen koppeling
    doc.mime_type = item.mime_type[:120]
    doc.size_bytes = item.size
    doc.content_sha256 = item.sha256
    doc.source_etag = item.etag
    doc.source_mtime = item.mtime
    doc.classification = src.classification
    doc.visibility = item.visibility
    doc.owner_sub = src.owner_sub
    # kid_allowed kan alleen bij een niet-gevoelige bron (database-CHECK); de adapter kan een item verder afschermen
    doc.kid_safe = src.kid_allowed and item.kid_safe
    doc.provenance = {"adapter": src.kind, "index_run": str(run.id)}
    doc.indexed_at = now
    session.flush()
    if item.text is None:
        return
    redact = redact_log_text if src.kind == "logs" else redact_document_text  # logs: ook kale tokens
    clean = redact(item.text)  # vóórdat er tekst in chunk komt
    pieces = (
        chunk_lines(
            clean, settings.ingest_chunk_chars
        )  # logs: per regel; een logregel is alleen tekst, nooit een opdracht
        if src.kind == "logs"
        else chunk_text(clean, settings.ingest_chunk_chars, settings.ingest_chunk_overlap)
    )
    for ordinal, (start, end, piece) in enumerate(pieces):
        session.add(
            Chunk(
                document_id=doc.id,
                source_id=src.id,
                ordinal=ordinal,
                text=piece,
                text_sha256=hashlib.sha256(piece.encode("utf-8")).hexdigest(),
                char_start=start,
                char_end=end,
            )
        )
        counts["fragmenten_nieuw"] += 1
    if not read_transcripts:
        return
    ordinal = len(pieces)
    for tr in item.transcripts:  # B07-004: tijdcodes alleen uit de bron, herkomst per transcript
        ref = TranscriptRef(
            id=uuid.uuid4(),
            document_id=doc.id,
            source_id=src.id,
            kind=tr.kind,
            origin=tr.origin,
            language=tr.language,
            external_ref=tr.external_ref[:1024],
            has_timecodes=True,
        )
        session.add(ref)
        session.flush()
        cues = tuple((a, b, redact_document_text(t)) for a, b, t in tr.cues)
        for start, end, piece in chunk_cues(cues, settings.ingest_chunk_chars):
            session.add(
                Chunk(
                    document_id=doc.id,
                    source_id=src.id,
                    ordinal=ordinal,
                    text=piece,
                    text_sha256=hashlib.sha256(piece.encode("utf-8")).hexdigest(),
                    start_ms=start,
                    end_ms=end,
                    transcript_id=ref.id,
                )
            )
            ordinal += 1
            counts["fragmenten_nieuw"] += 1
        counts["ondertitels"] = int(counts.get("ondertitels", 0)) + 1


def _complete_run(session: Session, src: IndexSource, run: IndexRun, adapter: Adapter, counts: dict[str, Any]) -> None:
    for reason, n in adapter.skipped().items():
        if n:
            counts["overgeslagen"][reason] = counts["overgeslagen"].get(reason, 0) + n
    session.flush()  # afstempelingen (indexed_at) van deze batch eerst wegschrijven (autoflush staat uit)
    if adapter.complete():
        cutoff = run.started_at or run.created_at
        gone = list(
            session.scalars(
                select(DocumentRef.id).where(
                    DocumentRef.source_id == src.id,
                    or_(DocumentRef.indexed_at.is_(None), DocumentRef.indexed_at < cutoff),
                )
            )
        )
        _drop_documents(session, gone)
        counts["documenten_verwijderd"] = len(gone)
    else:
        counts["verwijderen_overgeslagen"] = True  # niet alles gezien: niets als 'verdwenen' behandelen
    _finish(run, "succeeded")
    src.last_index_run_at = run.finished_at
    audit.record(
        session,
        domain="search",
        action="index.completed",
        entity_type="index_source",
        entity_id=str(src.id),
        principal=None,
        trace_id=str(run.trace_id),
        message_nl=f"Indexeren van bron '{src.name}' afgerond.",
        details={"index_run": str(run.id), "tellers": {k: v for k, v in counts.items() if k != "overgeslagen"}},
    )


def process_run(
    sessions: Callable[[], Session],
    settings: Settings,
    run_id: uuid.UUID,
    source_id: uuid.UUID,
    deadline: float,
) -> int:
    """Voert batches van één run uit tot hij klaar is of de tijd op is. Geeft het aantal batches."""
    adapter: Adapter | None = None
    stream: Iterator[Candidate] | None = None
    done = 0
    while True:
        with sessions() as s:
            src = s.scalars(select(IndexSource).where(IndexSource.id == source_id).with_for_update(read=True)).first()
            run = s.scalars(
                select(IndexRun)
                .where(IndexRun.id == run_id, IndexRun.status.in_(ACTIVE))
                .with_for_update(skip_locked=True)
            ).first()
            if run is None:
                return done
            if src is None:
                _finish(run, "failed", "bron_weg")
                s.commit()
                return done
            stop = _stop_reason(s, src)
            if stop is not None:
                code, purge = stop
                _finish(run, "failed", code)
                if purge:
                    service.purge_source(s, None, src, str(uuid.uuid4()), reason="toestemming_weg_tijdens_ingest")
                s.commit()
                return done
            counts = copy.deepcopy(run.counts) if run.counts else _empty_counts()
            detail = copy.deepcopy(run.error_detail or {})
            if run.status == "queued":
                run.status, run.started_at = "running", utcnow()
            factory = ADAPTERS.get(src.kind)
            if factory is None:
                _finish(run, "capability_unavailable", "adapter_niet_gebouwd")
                s.commit()
                return done
            if stream is None or adapter is None:
                adapter = factory(settings, src, s)
                problem = adapter.problem()
                if problem is not None:
                    _finish(run, "failed", problem)  # niets gelezen, niets verwijderd
                    run.error_detail = {**detail, "melding_nl": PROBLEM_TEXT_NL.get(problem, problem)}
                    s.commit()
                    return done
                cursor = str(detail.get("cursor") or "")
                stream = (c for c in adapter.candidates() if c.order > cursor)
            scopes = service.active_scopes(s, src.id)
            read_content = adapter.text_scope in scopes
            read_transcripts = read_content and "transcripts.read" in scopes
            skipped = list(detail.get("overgeslagen") or [])
            batch_end = False
            for _ in range(max(1, settings.ingest_batch_files)):
                cand = next(stream, None)
                if cand is None:
                    batch_end = True
                    break
                _index_one(s, settings, src, run, adapter, cand, read_content, counts, skipped, read_transcripts)
                detail["cursor"] = cand.order
            counts["batches"] = int(counts.get("batches", 0)) + 1
            detail["overgeslagen"] = skipped
            if batch_end:
                _complete_run(s, src, run, adapter, counts)
            run.counts = counts
            run.error_detail = detail
            s.commit()
            done += 1
            if batch_end:
                return done
        if time.monotonic() >= deadline:
            return done


def process(sessions: Callable[[], Session], settings: Settings) -> int:
    """Worker-stap: werkt wachtende en lopende ingest-runs af binnen het tijdsbudget van één ronde."""
    deadline = time.monotonic() + settings.ingest_step_budget_s
    with sessions() as s:
        todo = s.execute(
            select(IndexRun.id, IndexRun.source_id)
            .where(IndexRun.kind == "ingest", IndexRun.status.in_(ACTIVE))
            .order_by(IndexRun.created_at)
        ).all()
    batches = 0
    for run_id, source_id in todo:
        if source_id is None:  # bron verwijderd (ON DELETE SET NULL): run afsluiten
            with sessions() as s:
                orphan = s.get(IndexRun, run_id, with_for_update={"skip_locked": True})
                if orphan is not None and orphan.status in ACTIVE:
                    _finish(orphan, "failed", "bron_weg")
                s.commit()
            continue
        batches += process_run(sessions, settings, run_id, source_id, deadline)
        if time.monotonic() >= deadline:
            break
    return batches
