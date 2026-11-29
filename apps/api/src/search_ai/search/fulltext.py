"""Full-text zoeken (PostgreSQL ``tsvector``) met de gebruikers-ACL in de ``WHERE`` — dus vóór ranking.

De ingest (B07-002) vult de index voor bestandsbronnen; voor de andere bronsoorten zegt het antwoord eerlijk
``capability_unavailable`` (``capabilities.ingest``). Semantisch zoeken zonder geïnstalleerd lokaal embeddingmodel →
``501 capability_unavailable``.

**Paginering over een momentopname** (contract §5, S-P5-13): elke pagina noemt ``snapshot_id`` en het ``totaal``.
De momentopname is een vingerafdruk van wie zoekt, de zoekvraag, de filters en per leesbare bron de bronversie en de
nieuwste run (ingest of opschonen: id, status en aantal batches). Alle wijzigingen van de index lopen via zo'n run;
een nieuwe (ook nog wachtende) run, een andere ACL of een andere filter geeft op een vervolgpagina 409
``snapshot_changed`` (opnieuw beginnen). De ACL geldt op elke pagina opnieuw; filters komen er altijd bovenop.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from psycopg.errors import QueryCanceled
from sqlalchemy import Float, Select, and_, cast, func, select, text
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ..errors import ApiError
from ..pagination import decode_snapshot_cursor, encode_cursor
from ..security.auth import Principal
from ..timeutil import iso, utcnow
from . import acl, rls
from .ingest import STATUS_TEXT as INGEST_STATUS
from .models import Chunk, DocumentRef, IndexRun, IndexSource, SearchQuery, TranscriptRef
from .retention import keep_days

TS_CONFIG = "simple"
MARK_START, MARK_END = "«", "»"
HEADLINE_OPTS = f"MaxFragments=1,MaxWords=30,MinWords=8,StartSel={MARK_START},StopSel={MARK_END},FragmentDelimiter= … "
MAX_QUERY_LEN = 300
MAX_OFFSET = 10_000
# Elke herkomst heeft een label; een onbekende waarde geeft een fout in plaats van een resultaat zonder label.
ORIGIN_LABEL_NL = {
    "existing": "Bestaande ondertitel",
    "asr_opt_in": "Spraakherkenning (opt-in)",
    "machine_translation": "Machinevertaling",
}
WHY_NL = {
    "eigen_bron": "Dit komt uit een bron waarvan jij de eigenaar bent.",
    "leesrecht": "Je hebt leesrecht op deze bron gekregen.",
}


def player_link(kind: str, base_url: str | None, external_id: str) -> str | None:
    """Deeplink naar het item in de webspeler van Jellyfin/Jelly Leon; het adres komt uit de broninstelling."""
    if kind != "jellyfin" or not base_url or not external_id.startswith("item/"):
        return None
    return f"{base_url.rstrip('/')}/web/#/details?id={quote(external_id.removeprefix('item/'), safe='')}"


def origin_view(kind: str, origin: str, language: str | None) -> dict[str, Any]:
    return {
        "soort": kind,
        "waarde": origin,
        "taal": language,
        "machinevertaling": origin == "machine_translation",
        "label_nl": ORIGIN_LABEL_NL[origin],
    }


def snapshot_id(session: Session, principal: Principal, query: str, filters: dict[str, Any]) -> str:
    """Vingerafdruk van de momentopname (zelfde vorm als de Hub-catalogus: 20 hex-tekens van een SHA-256)."""
    readable = select(acl.readable_sources(principal).subquery().c.id)
    sources = session.execute(
        select(IndexSource.id, IndexSource.version).where(IndexSource.id.in_(readable)).order_by(IndexSource.id)
    ).all()
    newest_runs = session.execute(
        select(IndexRun.source_id, IndexRun.id, IndexRun.status, IndexRun.counts["batches"].astext)
        .where(IndexRun.source_id.in_(readable))
        .ext(distinct_on(IndexRun.source_id))
        .order_by(IndexRun.source_id, IndexRun.created_at.desc(), IndexRun.id.desc())
    ).all()
    basis = {
        "wie": [principal.subject, sorted(principal.roles)],
        "vraag": query,
        "filters": filters,
        "bronnen": [[str(sid), version] for sid, version in sources],
        "runs": [[str(sid), str(rid), status, batches] for sid, rid, status, batches in newest_runs],
    }
    return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()[:20]


def search(
    session: Session,
    principal: Principal,
    q: str,
    *,
    source_id: uuid.UUID | None,
    kind: str | None,
    limit: int,
    cursor: str | None,
    statement_timeout_ms: int = 5000,
    changed_after: datetime | None = None,
    changed_before: datetime | None = None,
    owner_sub: str | None = None,
    record_history: bool = True,
) -> dict[str, Any]:
    query = q.strip()
    if not query:
        raise ApiError(422, "lege_zoekvraag", "Vul een zoekterm in.")
    if len(query) > MAX_QUERY_LEN:
        raise ApiError(422, "zoekvraag_te_lang", f"De zoekvraag is te lang (max. {MAX_QUERY_LEN} tekens).")
    if changed_after is not None and changed_before is not None and changed_after >= changed_before:
        raise ApiError(
            422,
            "validation_error",
            "Het einde van de periode moet na het begin liggen.",
            {"fouten": [{"veld": "changed_before", "probleem": "ligt niet na changed_after", "type": "value_error"}]},
        )
    offset, wanted = decode_snapshot_cursor(cursor, maximum=MAX_OFFSET)
    filters = {
        "source_id": str(source_id) if source_id else None,
        "kind": kind,
        "changed_after": iso(changed_after),
        "changed_before": iso(changed_before),
        "owner_sub": owner_sub,
    }

    tsq = func.websearch_to_tsquery(TS_CONFIG, query)
    score = cast(func.ts_rank_cd(Chunk.tsv, tsq), Float).label("score")

    def matching[*T](stmt: Select[*T]) -> Select[*T]:
        stmt = (
            # join op (id, source_id): de samengestelde sleutels (migratie 0002) houden chunk en document bij één bron
            stmt.join(DocumentRef, and_(DocumentRef.id == Chunk.document_id, DocumentRef.source_id == Chunk.source_id))
            .join(IndexSource, IndexSource.id == DocumentRef.source_id)
            # herkomst van het fragment (B07-004); samengestelde sleutel: alleen een transcript van hetzelfde document
            .outerjoin(
                TranscriptRef,
                and_(TranscriptRef.id == Chunk.transcript_id, TranscriptRef.document_id == Chunk.document_id),
            )
            # ACL vóór ranking: alleen rijen die deze gebruiker mag zien komen bij ts_rank/ORDER BY/LIMIT/totaal.
            .where(acl.document_condition(principal))
            .where(Chunk.tsv.op("@@")(tsq))
        )
        # filters (B07 §1 "Filters") komen bovenop de ACL, nooit in plaats daarvan
        if source_id is not None:
            stmt = stmt.where(Chunk.source_id == source_id)
        if kind is not None:
            stmt = stmt.where(IndexSource.kind == kind)
        if owner_sub is not None:
            stmt = stmt.where(IndexSource.owner_sub == owner_sub)
        # periode op de wijzigingsdatum in de bron; zonder bekende datum valt een document buiten elke periode
        if changed_after is not None:
            stmt = stmt.where(DocumentRef.source_mtime >= changed_after)
        if changed_before is not None:
            stmt = stmt.where(DocumentRef.source_mtime < changed_before)
        return stmt

    rows_stmt = matching(
        select(
            Chunk.id,
            Chunk.document_id,
            Chunk.source_id,
            Chunk.start_ms,
            Chunk.end_ms,
            DocumentRef.title,
            DocumentRef.external_id,
            DocumentRef.uri,
            DocumentRef.mime_type,
            DocumentRef.source_mtime,
            DocumentRef.indexed_at,
            IndexSource.kind,
            IndexSource.name,
            IndexSource.base_url,
            TranscriptRef.kind.label("tr_kind"),
            TranscriptRef.origin.label("tr_origin"),
            TranscriptRef.language.label("tr_language"),
            (IndexSource.owner_sub == principal.subject).label("own"),
            score,
            func.ts_headline(TS_CONFIG, Chunk.text, tsq, HEADLINE_OPTS).label("snippet"),
        ).select_from(Chunk)
    )
    total_stmt = matching(select(func.count()).select_from(Chunk))
    # tijdlimiet (B07 §3) alleen voor deze transactie; een te zware zoekvraag geeft 503, nooit een half antwoord
    session.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(int(statement_timeout_ms))})
    try:
        # eerst de momentopname, dan de rijen: een wijziging daartussen maakt de vólgende pagina 409, nooit een gat
        snapshot = snapshot_id(session, principal, query, filters)
        if wanted is not None and wanted != snapshot:
            raise ApiError(
                409,
                "snapshot_changed",
                "De zoekresultaten zijn veranderd sinds de vorige pagina (nieuwe indexrun, ander leesrecht of andere "
                "filter). Begin opnieuw.",
                {"snapshot_id": snapshot},
            )
        # dubbel slot: de WHERE hierboven én de rijbeveiliging van de querierol (I14-14-03)
        with rls.as_query_role(session, principal, statement_timeout_ms) as conn:
            rows = conn.execute(rows_stmt.order_by(score.desc(), Chunk.id).offset(offset).limit(limit + 1)).all()
            total = int(conn.scalar(total_stmt) or 0)
            readable_count = int(
                conn.scalar(select(func.count()).select_from(acl.readable_sources(principal).subquery())) or 0
            )
    except OperationalError as exc:
        session.rollback()
        if isinstance(exc.orig, QueryCanceled):
            # foutcatalogus (contract 1.3 §5): 503 dependency_unavailable; de eigen situatie staat in details.reason
            raise ApiError(
                503,
                "dependency_unavailable",
                "De zoekopdracht duurde te lang en is afgebroken; maak de zoekvraag specifieker.",
                {"reason": "zoeken_tijdslimiet", "timeout_ms": int(statement_timeout_ms)},
                {"Retry-After": "5"},
            ) from exc
        raise
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = []
    for r in rows:
        why = "eigen_bron" if r.own else "leesrecht"
        item: dict[str, Any] = {
            "chunk_id": str(r.id),
            "document_id": str(r.document_id),
            "bron": {"id": str(r.source_id), "naam": r.name, "soort": r.kind},
            "titel": r.title,
            "uri": r.uri,
            "mime_type": r.mime_type,
            "bron_gewijzigd": iso(r.source_mtime),
            "laatst_geindexeerd": iso(r.indexed_at),
            "fragment": r.snippet,
            "score": round(float(r.score), 6),
            "zichtbaar_omdat": {"reden": why, "uitleg_nl": WHY_NL[why]},
        }
        # Tijdcodes alleen als de bron ze heeft (B07-004): nooit verzinnen. "Zoek moment": tijdcode + deeplink.
        if r.start_ms is not None:
            item["tijdcode"] = {"start_ms": r.start_ms, "eind_ms": r.end_ms}
            link = player_link(r.kind, r.base_url, r.external_id)
            if link is not None:
                item["deeplink"] = link
        # Fragment uit een ondertitel: altijd met herkomst; een machinevertaling heet in elk resultaat zo.
        if r.tr_origin is not None:
            item["herkomst"] = origin_view(r.tr_kind, r.tr_origin, r.tr_language)
        items.append(item)

    # vraag-en-antwoord (B07-005) bewaart de vraag nooit, ook niet als zoekgeschiedenis
    days = keep_days(session, "search_query") if record_history else 0
    if days > 0:
        session.add(
            SearchQuery(
                principal_sub=principal.subject,
                roles=sorted(principal.roles),
                query_text=query,
                mode="fulltext",
                filters=filters,
                result_count=len(items),
                source_ids=sorted({i["bron"]["id"] for i in items}),
                expires_at=utcnow() + timedelta(days=days),
            )
        )
        session.commit()
    return {
        "mode": "fulltext",
        "items": items,
        "totaal": total,
        "snapshot_id": snapshot,
        # verder dan MAX_OFFSET bladeren kan niet (de cursor zou 422 geven): maak de zoekvraag specifieker
        "next_cursor": (
            encode_cursor({"o": offset + limit, "s": snapshot}) if has_more and offset + limit <= MAX_OFFSET else None
        ),
        "fragment_markering": {"start": MARK_START, "eind": MARK_END},
        "doorzochte_bronnen": readable_count,
        "capabilities": {
            "fulltext": "beschikbaar",
            "semantic": "capability_unavailable",
            "ingest": INGEST_STATUS,
        },
        "melding_nl": (
            None
            if readable_count
            else "Er zijn (nog) geen bronnen die jij mag doorzoeken. Een beheerder moet een bron selecteren, de "
            "eigenaar moet toestemming geven en jou toegang geven."
        ),
        "zoekgeschiedenis_bewaard": days > 0,
        "observed_at": iso(utcnow()),
    }
