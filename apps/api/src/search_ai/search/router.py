"""Zoek-API ``/search/v1`` (contract §5). De Hub-UI toont de schermen; deze dienst levert alleen de API.

B07 noemt Hub-routes ``/api/v1/search…``; die zet de Hub om naar deze dienstroutes (ADR-0001).
Alle mutaties vereisen ``Idempotency-Key``; wijzigen van een bestaande bron vereist ``If-Match`` (ETag).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import SEARCH_PREFIX
from ..deps import check_if_match, etag, get_session, if_match, trace_id
from ..errors import capability_unavailable, conflict, forbidden, not_found
from ..idempotency import idempotency_key, run_idempotent
from ..pagination import MAX_LIMIT, offset_page
from ..security.auth import Principal, current_principal, require_admin, require_user_context
from ..timeutil import iso, utcnow
from . import acl, fulltext, ingest, qa, service
from .ingest import runner
from .models import AccessScope, IndexRun, IndexSource

router = APIRouter(prefix=SEARCH_PREFIX, tags=["zoeken (B07)"])

SourceKind = Literal["files", "immich", "jellyfin", "logs"]
Classification = Literal["internal", "sensitive"]
# Witruimte eromheen telt niet: een naam of gebruiker van alleen spaties is leeg en wordt geweigerd (422).
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Subject = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceCreate(Strict):
    kind: SourceKind
    name: Name
    description: str = Field(default="", max_length=2000)
    owner_sub: Subject | None = Field(default=None, description="Gegevenseigenaar (Hub-sub)")
    allowed_paths: list[str] = Field(default_factory=list, max_length=50)
    exclude_patterns: list[str] = Field(default_factory=list, max_length=50)
    base_url: str | None = Field(default=None, max_length=500)
    classification: Classification = "sensitive"
    kid_allowed: bool = False


class SourcePatch(Strict):
    name: Name | None = None
    description: str | None = Field(default=None, max_length=2000)
    allowed_paths: list[str] | None = Field(default=None, max_length=50)
    exclude_patterns: list[str] | None = Field(default=None, max_length=50)
    base_url: str | None = Field(default=None, max_length=500)
    classification: Classification | None = None
    kid_allowed: bool | None = None


class ConsentIn(Strict):
    scopes: list[str] = Field(min_length=1, max_length=10)
    consent_text_version: str = Field(max_length=40)
    bevestiging: Literal[True] = Field(description="Moet true zijn: de eigenaar heeft de toestemmingstekst gelezen")
    # Contract §5: tijden in ISO-8601 met tijdzone (bv. …Z); zonder tijdzone → 422 i.p.v. een interne fout.
    expires_at: AwareDatetime | None = None


class RevokeIn(Strict):
    reden: str = Field(default="", max_length=200)


class AccessIn(Strict):
    principal_type: Literal["user", "role"]
    principal_id: Subject


class ReindexIn(Strict):
    source_id: uuid.UUID


class ApiKeyIn(Strict):
    # alleen tekens die in een header horen: geen spaties, regeleinden of stuurtekens (geen headerinjectie)
    api_key: Annotated[str, StringConstraints(min_length=16, max_length=512, pattern=r"^[A-Za-z0-9._~+/=-]+$")]


def _load(session: Session, source_id: uuid.UUID, *, lock: bool = False) -> IndexSource:
    stmt = select(IndexSource).where(IndexSource.id == source_id)
    if lock:
        stmt = stmt.with_for_update()
    src = session.scalars(stmt).first()
    if src is None:
        raise not_found("Bron")
    return src


def _visible_source(session: Session, principal: Principal, source_id: uuid.UUID) -> IndexSource:
    """Beheerders zien alles; de eigenaar zijn eigen bron; anderen alleen bronnen die ze mogen doorzoeken."""
    src = _load(session, source_id)
    if principal.is_admin or (principal.subject == src.owner_sub and not principal.is_kid):
        return src
    readable = session.scalar(acl.readable_sources(principal).where(IndexSource.id == source_id))
    if readable is None:
        raise not_found("Bron")  # geen bestaan lekken
    return src


def _view(session: Session, src: IndexSource, principal: Principal, request: Request) -> dict[str, Any]:
    return service.source_view(session, src, principal, request.app.state.settings)


# ------------------------------------------------------------------ toestemmingstekst en bronnen
@router.get("/consent-text", summary="Actuele toestemmingstekst en scopes per bronsoort")
def consent_text(_p: Principal = Depends(current_principal)) -> dict[str, Any]:
    return {
        "version": service.CONSENT_TEXT_VERSION,
        "text_nl": service.CONSENT_TEXT_NL,
        "scopes": service.SCOPE_TITLES_NL,
        "scopes_per_kind": {k: list(v) for k, v in service.SCOPES_PER_KIND.items()},
        "niet_beschikbaar": {"ai.external": "Externe AI-verwerking: indexdata verlaat de NAS niet."},
    }


@router.get("/sources", summary="Bronnen (beheerder: alle; anderen: eigen en doorzoekbare)")
def list_sources(
    request: Request,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=MAX_LIMIT),
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
) -> dict[str, Any]:
    stmt = select(IndexSource).order_by(IndexSource.created_at, IndexSource.id)
    if not principal.is_admin:
        readable = IndexSource.id.in_(acl.readable_sources(principal))
        stmt = stmt.where(readable if principal.is_kid else or_(readable, IndexSource.owner_sub == principal.subject))
    items = [_view(session, s, principal, request) for s in session.scalars(stmt)]
    return {**offset_page(items, cursor, limit), "observed_at": iso(utcnow())}


@router.post("/sources", status_code=201, summary="Bron selecteren (concept; zonder toestemming wordt niets gelezen)")
def create_source(
    body: SourceCreate,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_admin),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        src = service.create_source(session, request.app.state.settings, principal, body.model_dump(), tid)
        session.flush()
        return 201, _view(session, src, principal, request), {"ETag": etag(src.version)}

    return run_idempotent(request, session, principal, key, body.model_dump(), action)


@router.get("/sources/{source_id}", summary="Eén bron (met ETag)")
def get_source(
    source_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
) -> JSONResponse:
    src = _visible_source(session, principal, source_id)
    return JSONResponse(_view(session, src, principal, request), headers={"ETag": etag(src.version)})


@router.patch("/sources/{source_id}", summary="Bron wijzigen (If-Match verplicht; paden alleen in concept/gepauzeerd)")
def patch_source(
    source_id: uuid.UUID,
    body: SourcePatch,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_admin),
    key: uuid.UUID = Depends(idempotency_key),
    given: str | None = Depends(if_match),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    payload = body.model_dump(exclude_unset=True)

    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        check_if_match(src.version, given)
        result = service.update_source(session, request.app.state.settings, principal, src, payload, tid)
        session.flush()
        return 200, {"bron": _view(session, src, principal, request), **result}, {"ETag": etag(src.version)}

    return run_idempotent(request, session, principal, key, {"id": str(source_id), **payload}, action)


@router.get(
    "/sources/{source_id}/preview", summary="Bronwizard: wat zou er gelezen worden? (alleen namen, geen inhoud)"
)
def preview_source(
    source_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
) -> dict[str, Any]:
    src = _load(session, source_id)
    is_owner = principal.subject == src.owner_sub and not principal.is_kid
    if not (principal.is_admin or is_owner):
        raise not_found("Bron")
    if src.kind not in service.PATH_KINDS:
        raise capability_unavailable(
            f"preview.{src.kind}", "Voorvertoning voor API-bronnen (Immich/Jellyfin) volgt met de adapters (B07-002)."
        )
    if src.status == "revoked":
        raise conflict("bron_ingetrokken", "Deze bron is ingetrokken.")
    settings = request.app.state.settings
    from .paths import preview

    result = preview(service.guard_for(settings, src), settings.preview_max_files)
    return {
        "source_id": str(src.id),
        "status": src.status,
        "paden": result.paths,
        "bestanden": result.files,
        "bytes": result.bytes,
        "overgeslagen": {
            "uitgesloten": result.skipped_excluded,
            "symlink": result.skipped_symlink,
            "speciaal": result.skipped_special,
            "onleesbaar": result.unreadable,
        },
        "afgekapt": result.truncated,
        # Bestandsnamen alleen voor de eigenaar zelf; een beheerder ziet tellingen (beheren ≠ meelezen).
        "voorbeeld": result.sample if is_owner else [],
        "voorbeeld_verborgen": not is_owner,
        "vaste_uitsluitingen": [*service.guard_for(settings, src).all_excludes[:12], "…"],
        "inhoud_gelezen": False,
        "observed_at": iso(utcnow()),
    }


# ------------------------------------------------------------------ toestemming, pauzeren, intrekken
@router.post("/sources/{source_id}/consent", summary="Toestemming geven (alleen de gegevenseigenaar zelf)")
def give_consent(
    source_id: uuid.UUID,
    body: ConsentIn,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    payload = body.model_dump(mode="json")

    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        if principal.subject != src.owner_sub and not principal.is_admin:
            raise not_found("Bron")
        service.grant_consent(
            session,
            request.app.state.settings,
            principal,
            src,
            body.scopes,
            body.consent_text_version,
            body.expires_at,
            tid,
        )
        session.flush()
        return 200, _view(session, src, principal, request), {"ETag": etag(src.version)}

    return run_idempotent(request, session, principal, key, {"id": str(source_id), **payload}, action)


def _simple_transition(name: str) -> Any:
    def endpoint(
        source_id: uuid.UUID,
        request: Request,
        session: Session = Depends(get_session),
        principal: Principal = Depends(require_admin),
        key: uuid.UUID = Depends(idempotency_key),
        tid: str = Depends(trace_id),
    ) -> JSONResponse:
        def action() -> tuple[int, Any, dict[str, str]]:
            src = _load(session, source_id, lock=True)
            getattr(service, name)(session, principal, src, tid)
            session.flush()
            return 200, _view(session, src, principal, request), {"ETag": etag(src.version)}

        return run_idempotent(request, session, principal, key, {"id": str(source_id), "op": name}, action)

    return endpoint


router.add_api_route(
    "/sources/{source_id}/pause",
    _simple_transition("pause"),
    methods=["POST"],
    summary="Bron pauzeren (niet doorzoekbaar, niet indexeren)",
)
router.add_api_route(
    "/sources/{source_id}/resume",
    _simple_transition("resume"),
    methods=["POST"],
    summary="Bron hervatten (alleen met toestemming voor exact deze selectie)",
)


@router.post("/sources/{source_id}/revoke", summary="Toestemming intrekken: alle indexdata van de bron verwijderen")
def revoke_source(
    source_id: uuid.UUID,
    request: Request,
    body: RevokeIn | None = None,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    reden = body.reden if body else ""

    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        if not (principal.is_admin or (principal.subject == src.owner_sub and not principal.is_kid)):
            raise not_found("Bron")
        run = service.revoke(session, request.app.state.settings, principal, src, reden, tid)
        session.flush()
        return (
            200,
            {"bron": _view(session, src, principal, request), "opschonen": service.run_dict(run)},
            {"ETag": etag(src.version)},
        )

    return run_idempotent(request, session, principal, key, {"id": str(source_id), "reden": reden}, action)


@router.delete("/sources/{source_id}/index", summary="Indexdata van een bron verwijderen (toestemming blijft)")
def purge_index(
    source_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_admin),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        run = service.purge_source(session, principal, src, tid, reason="handmatig_opschonen")
        from .. import audit

        audit.record(
            session,
            domain="search",
            action="index.purged",
            entity_type="index_source",
            entity_id=str(src.id),
            principal=principal,
            trace_id=tid,
            message_nl=f"Indexdata van bron '{src.name}' verwijderd (handmatig).",
            details={"index_run": str(run.id), "status": run.status},
        )
        session.flush()
        return 200, service.run_dict(run), {}

    return run_idempotent(request, session, principal, key, {"id": str(source_id), "op": "purge"}, action)


# ------------------------------------------------------------------ ACL
@router.get("/sources/{source_id}/access", summary="Toegangslijst (ACL) van een bron")
def list_access(
    source_id: uuid.UUID, session: Session = Depends(get_session), principal: Principal = Depends(require_admin)
) -> dict[str, Any]:
    src = _load(session, source_id)
    return {"items": [service.access_dict(a) for a in service.acl_entries(session, src.id)]}


@router.post("/sources/{source_id}/access", status_code=201, summary="Leesrecht geven aan gebruiker of rol")
def add_access(
    source_id: uuid.UUID,
    body: AccessIn,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_admin),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        entry = service.add_access(session, principal, src, body.principal_type, body.principal_id, tid)
        session.flush()
        return 201, service.access_dict(entry), {}

    return run_idempotent(request, session, principal, key, {"id": str(source_id), **body.model_dump()}, action)


@router.delete("/sources/{source_id}/access/{access_id}", summary="Leesrecht intrekken")
def remove_access(
    source_id: uuid.UUID,
    access_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_admin),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        entry = session.get(AccessScope, access_id)
        if entry is None or entry.source_id != src.id or entry.revoked_at is not None:
            raise not_found("Toegangsregel")
        service.remove_access(session, principal, src, entry, tid)
        session.flush()
        return 200, {"id": str(access_id), "ingetrokken": True}, {}

    return run_idempotent(request, session, principal, key, {"id": str(source_id), "access": str(access_id)}, action)


@router.put(
    "/sources/{source_id}/api-key",
    summary="API-sleutel van de bron-app instellen (versleuteld in de kluis; nooit terug te lezen, alleen laatste 4)",
)
def put_api_key(
    source_id: uuid.UUID,
    body: ApiKeyIn,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        src = _load(session, source_id, lock=True)
        if principal.is_kid or not (principal.is_admin or principal.subject == src.owner_sub):
            raise not_found("Bron")
        out = service.set_api_key(session, request.app.state.vault, principal, src, body.api_key, tid)
        session.flush()
        return 200, out, {}

    # alleen de HMAC van het verzoek wordt bewaard (idempotency), nooit de sleutel zelf
    return run_idempotent(request, session, principal, key, {"id": str(source_id), **body.model_dump()}, action)


@router.get(
    "/documents/{document_id}/thumbnail",
    summary="Miniatuur: niet in deze dienst (501); miniaturen lopen via de Hub",
    responses={501: {"description": "capability_unavailable: de index bevat geen beeldbytes"}},
)
def thumbnail(document_id: uuid.UUID, _p: Principal = Depends(require_user_context)) -> None:
    raise capability_unavailable(
        "search.thumbnail",
        "Miniaturen staan niet in de zoekindex; de Hub toont ze via zijn eigen koppeling met Immich.",
    )


# ------------------------------------------------------------------ runs, herindexeren, zoeken, privacy
@router.get(
    "/sources/{source_id}/runs",
    summary="Indexstatus: index-/purge-runs met tellers; namen van overgeslagen bestanden alleen voor de eigenaar",
)
def list_runs(
    source_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=MAX_LIMIT),
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
) -> dict[str, Any]:
    src = _load(session, source_id)
    is_owner = principal.subject == src.owner_sub and not principal.is_kid
    if not (principal.is_admin or is_owner):
        raise not_found("Bron")

    def view(r: IndexRun) -> dict[str, Any]:
        d = service.run_dict(r)
        if r.kind == "ingest":
            # ADR-0003 punt 5: bestandsnamen alleen voor de eigenaar; een beheerder ziet tellingen
            d["mislukte_bestanden"] = list((r.error_detail or {}).get("overgeslagen") or []) if is_owner else []
            d["mislukte_bestanden_verborgen"] = not is_owner
            d["melding_nl"] = (r.error_detail or {}).get("melding_nl")
        return d

    runs = session.scalars(select(IndexRun).where(IndexRun.source_id == src.id).order_by(IndexRun.created_at.desc()))
    items = [view(r) for r in runs]
    return {
        **offset_page(items, cursor, limit),
        "laatste_indexrun": next((i for i in items if i["kind"] == "ingest"), None),
    }


@router.post(
    "/reindex",
    status_code=202,
    summary="Indexeren aanvragen (B07-002): 202 met de run; een lopende run van de bron wordt teruggegeven",
    responses={
        409: {"description": "geen_toestemming: geen actieve, geldige toestemming of bron niet actief"},
        501: {"description": "capability_unavailable: voor deze bronsoort is nog geen adapter gebouwd"},
    },
)
def reindex(
    body: ReindexIn,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_admin),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        # bronrij vergrendeld: twee gelijktijdige verzoeken lopen na elkaar en het tweede krijgt de lopende run
        src = _load(session, body.source_id, lock=True)
        consent = service.active_consent(session, src.id)
        if (
            src.status != "active"
            or consent is None
            or (consent.expires_at is not None and consent.expires_at <= utcnow())
        ):
            raise conflict(
                "geen_toestemming",
                "Deze bron heeft geen actieve toestemming; er wordt niets gelezen of geïndexeerd.",
                {"status": src.status},
            )
        if ingest.ADAPTERS.get(src.kind) is None:
            raise capability_unavailable(
                f"search.ingest.{src.kind}",
                "Indexeren van deze bronsoort is in deze versie nog niet gebouwd; er wordt niets gelezen.",
            )
        run, new = runner.request_run(session, principal, src, tid)
        session.flush()
        return 202, {"run": service.run_dict(run), "nieuw": new}, {}

    return run_idempotent(request, session, principal, key, body.model_dump(mode="json"), action)


@router.get(
    "/search",
    summary="Zoeken (full-text; ACL vóór ranking; gepagineerd over een momentopname). Semantisch: 501 zonder lokaal "
    "model",
    responses={
        409: {
            "description": "snapshot_changed: de momentopname van de cursor bestaat niet meer (nieuwe indexrun, ander "
            "leesrecht of andere filter); begin opnieuw zonder cursor. details.snapshot_id is de huidige"
        },
        429: {"description": "rate_limited: te veel zoekopdrachten per gebruiker (met Retry-After)"},
        501: {"description": "capability_unavailable: semantisch/hybride zoeken zonder lokaal model"},
        503: {
            "description": "dependency_unavailable (details.reason zoeken_tijdslimiet): de zoekopdracht duurde te lang "
            "en is afgebroken (met Retry-After)"
        },
    },
)
def search(
    request: Request,
    q: str = Query(min_length=1, max_length=300),
    mode: Literal["fulltext", "semantic", "hybrid"] = "fulltext",
    source_id: uuid.UUID | None = Query(default=None, description="Filter op één bron."),
    kind: SourceKind | None = Query(default=None, description="Filter op bronsoort."),
    owner_sub: Subject | None = Query(default=None, description="Filter op de eigenaar (Hub-sub) van de bron."),
    changed_after: AwareDatetime | None = Query(
        default=None, description="Periode: gewijzigd in de bron op of na dit moment (ISO-8601 met tijdzone)."
    ),
    changed_before: AwareDatetime | None = Query(
        default=None, description="Periode: gewijzigd in de bron vóór dit moment (ISO-8601 met tijdzone)."
    ),
    cursor: str | None = Query(
        default=None, description="next_cursor van de vorige pagina; hoort bij één momentopname (snapshot_id)."
    ),
    limit: int = Query(default=20, ge=1, le=100),
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
) -> dict[str, Any]:
    request.app.state.search_limiter.check(principal.audit_id)
    if mode != "fulltext":
        raise capability_unavailable(
            f"search.{mode}",
            "Semantisch/hybride zoeken vereist een lokaal embeddingmodel (optionele app, standaard uit) en volgt in "
            "B07-003.",
        )
    return fulltext.search(
        session,
        principal,
        q,
        source_id=source_id,
        kind=kind,
        limit=limit,
        cursor=cursor,
        statement_timeout_ms=request.app.state.settings.search_statement_timeout_ms,
        changed_after=changed_after,
        changed_before=changed_before,
        owner_sub=owner_sub,
    )


@router.get(
    "/answer",
    summary="Vraag-en-antwoord (B07-005): toegestane passages met bron en onzekerheid; een antwoord alleen met een "
    "lokale taalmodel-app (standaard uit)",
    responses={
        422: {"description": "vraag_zonder_zoekwoorden of validation_error"},
        429: {"description": "rate_limited: te veel vragen per gebruiker (met Retry-After)"},
        501: {"description": "capability_unavailable (ai.external): indexdata verlaat de NAS niet"},
        503: {"description": "dependency_unavailable (details.reason zoeken_tijdslimiet)"},
    },
)
def answer(
    request: Request,
    q: str = Query(min_length=1, max_length=300, description="De vraag; wordt niet bewaard."),
    limit: int = Query(default=5, ge=1, le=qa.MAX_PASSAGES, description="Hoeveel passages hooguit."),
    processing: Literal["local", "external"] = Query(
        default="local", description="Alleen 'local'. 'external' geeft 501: indexdata verlaat de NAS niet."
    ),
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_user_context),
) -> dict[str, Any]:
    request.app.state.search_limiter.check(principal.audit_id)
    if processing != "local":
        raise capability_unavailable(
            "ai.external", "Externe AI-verwerking is niet beschikbaar: indexdata verlaat de NAS niet."
        )
    return qa.answer(
        session,
        principal,
        q,
        request.app.state.settings,
        limit=limit,
        transport=request.app.state.llm_transport,
    )


@router.get("/privacy/coverage", summary="Privacydekking: per bron toestemming, scopes, toegang en afgeleide data")
def privacy_coverage(
    request: Request, session: Session = Depends(get_session), principal: Principal = Depends(require_user_context)
) -> dict[str, Any]:
    if principal.is_kid:
        raise forbidden("kinderprofiel", "Een kinderprofiel heeft geen toegang tot het privacyoverzicht.")
    return service.coverage(session, principal, request.app.state.settings)


@router.get(
    "/privacy/report",
    summary="Privacyrapport (B07-006) van de ingelogde gebruiker: eigen bronnen, scopes, afgeleide data en leesrecht",
)
def privacy_report(
    session: Session = Depends(get_session), principal: Principal = Depends(require_user_context)
) -> dict[str, Any]:
    if principal.is_kid:
        raise forbidden("kinderprofiel", "Een kinderprofiel heeft geen toegang tot het privacyrapport.")
    return service.privacy_report(session, principal)


@router.get(
    "/export/settings",
    summary="Instellingen exporteren (B07-006): bronnen, toestemming, leesrechten en bewaartermijnen; zonder geheimen "
    "en zonder index",
)
def export_settings(session: Session = Depends(get_session), _p: Principal = Depends(require_admin)) -> JSONResponse:
    return JSONResponse(
        service.export_settings(session),
        headers={"Content-Disposition": 'attachment; filename="zoeken-instellingen.json"', "Cache-Control": "no-store"},
    )


@router.get("/retention", summary="Bewaartermijnen (standaard: zoekgeschiedenis en transcripten niet bewaren)")
def retention_view(session: Session = Depends(get_session), _p: Principal = Depends(require_admin)) -> dict[str, Any]:
    from .retention import DEFAULT_KEEP_DAYS, keep_days

    return {"items": [{"scope": s, "keep_days": keep_days(session, s)} for s in DEFAULT_KEEP_DAYS]}
