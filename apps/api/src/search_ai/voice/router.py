"""Spraak-API ``/voice/v1`` (B15). Gebouwd: getypte sessies, transcriptbeheer, toestemming en datatools (S-P5-20).

Spraakherkenning (``stt``) is hier bewust **niet** gebouwd: volgens het contract (BG-06) is Jelly Leon de enige
spraakproducent en zoeken leest alleen de uitkomst. Een spraakbeurt geeft daarom ``501 capability_unavailable``, na de
toestemmingscontrole. Audio wordt nooit gelezen of opgeslagen; alleen tekst en status staan in de database.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import VOICE_PREFIX, audit
from ..deps import get_session, trace_id
from ..errors import ApiError, capability_unavailable, forbidden, not_found
from ..idempotency import idempotency_key, run_idempotent
from ..pagination import MAX_LIMIT, offset_page
from ..redact import redact_document_text
from ..security.auth import Principal, current_principal, require_user_context
from ..timeutil import iso, utcnow
from . import intents, service, tts
from .models import AudioConsent, ContextScope, Transcript, TtsJob, VoiceSession

router = APIRouter(prefix=VOICE_PREFIX, tags=["spraak (B15)"])

CAPABILITIES = {
    "typed_chat": "available",
    "stt": "capability_unavailable",
    "tts": "capability_unavailable",
    "intent_router": "available",
    "local_llm": "capability_unavailable",
}
CONSENT_TEXT_VERSION = "b15-2026-12"
DEFAULT_TTL_S = 3600
MAX_TTL_S = 8 * 3600

Device = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: Device
    input_mode: Literal["text", "push_to_talk"] = "text"
    ttl_s: int = Field(DEFAULT_TTL_S, ge=60, le=MAX_TTL_S)


class TurnCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class ContextCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context_kind: Literal["room", "profile", "device"]
    context_ref: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    session_id: uuid.UUID | None = None
    bevestiging: Literal[True]
    expires_at: AwareDatetime


class ConsentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: Device
    kind: Literal["microphone", "stt_processing", "transcript_retention", "download"]
    consent_text_version: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    bevestiging: Literal[True]
    expires_at: AwareDatetime | None = None


def _session_view(vs: VoiceSession) -> dict[str, Any]:
    return {
        "id": str(vs.id),
        "device_id": vs.device_id,
        "status": vs.status,
        "input_mode": vs.input_mode,
        "stt_provider": vs.stt_provider,
        "started_at": iso(vs.started_at),
        "expires_at": iso(vs.expires_at),
        "ended_at": iso(vs.ended_at) if vs.ended_at else None,
        "end_reason": vs.end_reason,
    }


def _transcript_view(t: Transcript) -> dict[str, Any]:
    return {
        "id": str(t.id),
        "ordinal": t.ordinal,
        "role": t.role,
        "origin": t.origin,
        "text": t.text,
        "stt_confidence": t.stt_confidence,
        "confirmed": t.confirmed_at is not None,
        "created_at": iso(t.created_at),
    }


def _consent_view(c: AudioConsent) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "device_id": c.device_id,
        "kind": c.kind,
        "consent_text_version": c.consent_text_version,
        "granted_at": iso(c.granted_at),
        "expires_at": iso(c.expires_at) if c.expires_at else None,
        "revoked_at": iso(c.revoked_at) if c.revoked_at else None,
    }


def _audit(session: Session, p: Principal, tid: str, action: str, etype: str, eid: Any, msg: str) -> None:
    # nooit tekst of audio in het auditspoor (B15-006)
    audit.record(
        session,
        domain="voice",
        action=action,
        entity_type=etype,
        entity_id=str(eid),
        principal=p,
        trace_id=tid,
        message_nl=msg,
    )


@router.get("/status", summary="Welke spraakfuncties zijn beschikbaar? (getypte invoer: ja; stt/tts/llm: nee)")
def status(request: Request, _p: Principal = Depends(current_principal)) -> dict[str, Any]:
    on = tts.configured(request.app.state.settings) is not None  # alleen "available" als de tts-app is ingesteld
    return {
        "capabilities": {**CAPABILITIES, "tts": "available" if on else "capability_unavailable"},
        "optional_apps": {
            "stt": {"app": "stt (faster-whisper)", "status": "niet_geinstalleerd", "standaard": "uit"},
            "tts": {"app": "tts (Piper)", "status": "ingesteld" if on else "niet_geinstalleerd", "standaard": "uit"},
            "llm": {"app": "ollama", "status": "niet_geinstalleerd", "standaard": "uit"},
        },
        "privacy": {
            "ruwe_audio_opslaan": False,
            "transcripten_bewaren_standaard": False,
            "achtergrond_luisteren": False,
        },
        "consent_text_version": CONSENT_TEXT_VERSION,
        "fallback_nl": "Spraak is nog niet beschikbaar. Typ je vraag; acties lopen altijd via een voorstel.",
        "observed_at": iso(utcnow()),
    }


# ------------------------------------------------------------------ sessies
@router.post("/sessions", status_code=201, summary="Sessie starten (getypt of push-to-talk, met verlooptijd)")
def start_session(
    body: SessionCreate,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        now = utcnow()
        vs = VoiceSession(
            principal_sub=p.subject,
            device_id=body.device_id,
            input_mode=body.input_mode,
            started_at=now,
            last_seen_at=now,
            expires_at=now + timedelta(seconds=body.ttl_s),
        )
        session.add(vs)
        session.flush()
        _audit(session, p, tid, "voice.session.started", "voice_session", vs.id, "Sessie gestart.")
        return 201, _session_view(vs), {}

    return run_idempotent(request, session, p, key, body.model_dump(), action)


@router.get("/sessions", summary="Eigen sessies")
def list_sessions(
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=MAX_LIMIT),
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
) -> dict[str, Any]:
    rows = session.scalars(
        select(VoiceSession).where(VoiceSession.principal_sub == p.subject).order_by(VoiceSession.started_at.desc())
    )
    return {**offset_page([_session_view(v) for v in rows], cursor, limit), "observed_at": iso(utcnow())}


@router.get("/sessions/{session_id}", summary="Eén eigen sessie")
def get_voice_session(
    session_id: uuid.UUID, session: Session = Depends(get_session), p: Principal = Depends(require_user_context)
) -> dict[str, Any]:
    return _session_view(service.owned_session(session, p, session_id))


@router.post("/sessions/{session_id}/end", summary="Sessie beëindigen (transcripten verdwijnen bij bewaartermijn 0)")
def end_session(
    session_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        vs = service.owned_session(session, p, session_id, lock=True)
        if vs.status == "active":
            service.finish(session, vs, "ended", "gebruiker")
            _audit(session, p, tid, "voice.session.ended", "voice_session", vs.id, "Sessie beëindigd.")
        return 200, _session_view(vs), {}

    return run_idempotent(request, session, p, key, {"id": str(session_id)}, action)


@router.delete("/sessions/{session_id}", summary="Sessie verwijderen (transcripten, intenties en tts-rijen gaan mee)")
def delete_session(
    session_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        vs = service.owned_session(session, p, session_id, lock=True)
        service.purge_idempotency(session, vs.principal_sub, vs.id)
        session.delete(vs)  # ON DELETE CASCADE ruimt de afhankelijke rijen op
        session.flush()
        _audit(session, p, tid, "voice.session.deleted", "voice_session", session_id, "Sessie verwijderd.")
        return 200, {"id": str(session_id), "verwijderd": True}, {}

    return run_idempotent(request, session, p, key, {"id": str(session_id)}, action)


# ------------------------------------------------------------------ beurten en transcripten
@router.post("/sessions/{session_id}/turns", status_code=201, summary="Getypte beurt (altijd beschikbaar)")
def typed_turn(
    session_id: uuid.UUID,
    body: TurnCreate,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        vs = service.owned_session(session, p, session_id, lock=True)
        service.require_active(session, vs)
        n = session.scalar(select(func.count()).where(Transcript.session_id == vs.id)) or 0
        if n >= service.MAX_TURNS:
            raise ApiError(409, "te_veel_beurten", "Deze sessie zit vol; start een nieuwe sessie.")
        now = utcnow()
        vs.last_seen_at = now
        t = Transcript(
            session_id=vs.id,
            ordinal=(session.scalar(select(func.max(Transcript.ordinal)).where(Transcript.session_id == vs.id)) or 0)
            + 1,
            role="user",
            origin="typed",
            text=redact_document_text(body.text),
            scrubbed=True,
            confirmed_at=now,  # zelf getypt: geen bevestiging nodig
            expires_at=vs.expires_at,
        )
        session.add(t)
        session.flush()
        return 201, _transcript_view(t), {}

    return run_idempotent(request, session, p, key, {"id": str(session_id), **body.model_dump()}, action)


@router.post(
    "/sessions/{session_id}/speech-turns", summary="Spraakbeurt (toestemming vereist; stt volgt via Jelly Leon)"
)
def speech_turn(
    session_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
) -> None:
    """De body (audio) wordt nooit gelezen. Volgorde: eigenaar, actief, toestemming (403), pas dan 501."""
    vs = service.owned_session(session, p, session_id)
    service.require_active(session, vs)
    for kind in ("microphone", "stt_processing"):
        if not service.has_consent(session, p, vs.device_id, kind):
            raise forbidden(
                "toestemming_ontbreekt",
                "Voor spraak is toestemming nodig voor microfoon en spraakverwerking op dit apparaat. "
                "Typen kan altijd.",
            )
    raise capability_unavailable(
        "voice.stt",
        "Spraakherkenning is niet beschikbaar in deze dienst (Jelly Leon is de spraakproducent). Typ je vraag.",
    )


@router.get("/sessions/{session_id}/transcripts", summary="Transcripten van een eigen sessie")
def list_transcripts(
    session_id: uuid.UUID, session: Session = Depends(get_session), p: Principal = Depends(require_user_context)
) -> dict[str, Any]:
    vs = service.owned_session(session, p, session_id)
    rows = session.scalars(select(Transcript).where(Transcript.session_id == vs.id).order_by(Transcript.ordinal))
    return {"items": [_transcript_view(t) for t in rows], "observed_at": iso(utcnow())}


@router.post("/sessions/{session_id}/transcripts/{transcript_id}/confirm", summary="Herkende tekst bevestigen")
def confirm_transcript(
    session_id: uuid.UUID,
    transcript_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        vs = service.owned_session(session, p, session_id, lock=True)
        service.require_active(session, vs)
        t = session.scalars(
            select(Transcript).where(Transcript.id == transcript_id, Transcript.session_id == vs.id)
        ).first()
        if t is None:
            raise not_found("Transcript")
        if t.confirmed_at is None:
            t.confirmed_at = utcnow()  # alleen bevestigen; er ontstaat nooit zelf een intent of actie
        return 200, _transcript_view(t), {}

    return run_idempotent(request, session, p, key, {"id": str(session_id), "transcript": str(transcript_id)}, action)


@router.post(
    "/sessions/{session_id}/transcripts/{transcript_id}/speech",
    summary="Uitspraak van een tekst uit een eigen sessie (audio/wav, alleen op verzoek, nooit bewaard)",
    responses={200: {"content": {"audio/wav": {}}}},
)
def speak(
    session_id: uuid.UUID,
    transcript_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    _key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> Response:
    """Bewust niet via ``run_idempotent``: dat zou het antwoord (audio) in ``idempotency_record`` bewaren."""
    vs = service.owned_session(session, p, session_id)
    service.require_active(session, vs)
    t = session.scalars(
        select(Transcript).where(Transcript.id == transcript_id, Transcript.session_id == vs.id)
    ).first()
    if t is None:
        raise not_found("Transcript")
    settings = request.app.state.settings
    if tts.configured(settings) is None:
        raise capability_unavailable("voice.tts", "Uitspraak is niet beschikbaar; de tekst blijft gewoon staan.")
    job = TtsJob(
        session_id=vs.id, transcript_id=t.id, provider="piper", voice=settings.tts_voice, char_count=len(t.text)
    )
    session.add(job)
    session.commit()  # status staat vast vóór de netwerkaanroep en blijft ook bij een storing
    try:
        wav = tts.synthesize(settings, t.text)
    except tts.TtsError as exc:
        job.status, job.error_code, job.finished_at = "failed", exc.code, utcnow()
        _audit(session, p, tid, "voice.tts.failed", "tts_job", job.id, "Uitspraak mislukt.")
        session.commit()
        raise ApiError(
            503,
            "engine_unavailable",
            "De uitspraak is nu niet beschikbaar; de tekst blijft staan. Probeer het later opnieuw.",
            {"capability": "voice.tts"},
            {"Retry-After": "30"},
        ) from exc
    except Exception:
        job.status, job.error_code, job.finished_at = "failed", "intern", utcnow()
        session.commit()
        raise
    job.status, job.finished_at = "done", utcnow()
    _audit(session, p, tid, "voice.tts.done", "tts_job", job.id, "Uitspraak geleverd.")
    session.commit()
    return Response(wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.delete("/sessions/{session_id}/transcripts", summary="Transcripten van een sessie wissen (sessie blijft)")
def clear_transcripts(
    session_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        vs = service.owned_session(session, p, session_id, lock=True)
        n = session.query(Transcript).filter(Transcript.session_id == vs.id).delete()
        service.purge_idempotency(session, vs.principal_sub, vs.id)
        _audit(session, p, tid, "voice.transcripts.cleared", "voice_session", vs.id, "Transcripten gewist.")
        return 200, {"id": str(vs.id), "gewist": n}, {}

    return run_idempotent(request, session, p, key, {"id": str(session_id)}, action)


# ------------------------------------------------------------------ toestemming
@router.get("/consents", summary="Eigen toestemmingen")
def list_consents(
    session: Session = Depends(get_session), p: Principal = Depends(require_user_context)
) -> dict[str, Any]:
    rows = session.scalars(
        select(AudioConsent).where(AudioConsent.principal_sub == p.subject).order_by(AudioConsent.granted_at)
    )
    return {"items": [_consent_view(c) for c in rows], "observed_at": iso(utcnow())}


@router.post("/consents", status_code=201, summary="Toestemming geven voor dit apparaat en deze soort (opt-in)")
def grant_consent(
    body: ConsentCreate,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    if body.consent_text_version != CONSENT_TEXT_VERSION:
        raise ApiError(
            409,
            "toestemmingstekst_verouderd",
            "Toon de huidige toestemmingstekst en vraag opnieuw.",
            {"huidige_versie": CONSENT_TEXT_VERSION},
        )
    if body.expires_at is not None and body.expires_at <= utcnow():
        raise ApiError(422, "verlopen_toestemming", "De einddatum van de toestemming ligt in het verleden.")

    def action() -> tuple[int, Any, dict[str, str]]:
        c = AudioConsent(
            principal_sub=p.subject,
            device_id=body.device_id,
            kind=body.kind,
            granted=True,
            consent_text_version=body.consent_text_version,
            expires_at=body.expires_at,
        )
        session.add(c)
        session.flush()
        _audit(session, p, tid, "voice.consent.granted", "audio_consent", c.id, f"Toestemming {body.kind} gegeven.")
        return 201, _consent_view(c), {}

    return run_idempotent(request, session, p, key, body.model_dump(mode="json"), action)


@router.post("/consents/{consent_id}/revoke", summary="Toestemming intrekken")
def revoke_consent(
    consent_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        c = session.scalars(
            select(AudioConsent).where(AudioConsent.id == consent_id, AudioConsent.principal_sub == p.subject)
        ).first()
        if c is None:
            raise not_found("Toestemming")
        if c.revoked_at is None:
            c.revoked_at = utcnow()
            _audit(
                session, p, tid, "voice.consent.revoked", "audio_consent", c.id, f"Toestemming {c.kind} ingetrokken."
            )
        return 200, _consent_view(c), {}

    return run_idempotent(request, session, p, key, {"id": str(consent_id)}, action)


# ------------------------------------------------------------------ intenties en context (S-P5-21)
def _context_view(c: ContextScope) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "context_kind": c.context_kind,
        "context_ref": c.context_ref,
        "session_id": str(c.session_id) if c.session_id else None,
        "granted_at": iso(c.granted_at),
        "expires_at": iso(c.expires_at),
        "revoked_at": iso(c.revoked_at) if c.revoked_at else None,
    }


@router.get("/contexts", summary="Eigen context (kamer, profiel, apparaat) met verlooptijd")
def list_contexts(
    session: Session = Depends(get_session), p: Principal = Depends(require_user_context)
) -> dict[str, Any]:
    rows = session.scalars(
        select(ContextScope).where(ContextScope.principal_sub == p.subject).order_by(ContextScope.granted_at)
    )
    return {"items": [_context_view(c) for c in rows], "observed_at": iso(utcnow())}


@router.post("/contexts", status_code=201, summary="Context toestaan (expliciete toestemming, met verlooptijd)")
def grant_context(
    body: ContextCreate,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    now = utcnow()
    if body.expires_at <= now:
        raise ApiError(422, "verlopen_toestemming", "De einddatum van de context ligt in het verleden.")
    if body.expires_at > now + timedelta(seconds=MAX_TTL_S):
        raise ApiError(422, "verloop_te_lang", "Context mag hooguit 8 uur geldig zijn.")

    def action() -> tuple[int, Any, dict[str, str]]:
        if body.session_id is not None:
            service.owned_session(session, p, body.session_id)
        c = ContextScope(
            session_id=body.session_id,
            principal_sub=p.subject,
            context_kind=body.context_kind,
            context_ref=body.context_ref,
            granted_by=p.subject,
            expires_at=body.expires_at,
        )
        session.add(c)
        session.flush()
        _audit(session, p, tid, "voice.context.granted", "context_scope", c.id, f"Context {body.context_kind} gegeven.")
        return 201, _context_view(c), {}

    return run_idempotent(request, session, p, key, body.model_dump(mode="json"), action)


@router.post("/contexts/{context_id}/revoke", summary="Context intrekken (werkt direct)")
def revoke_context(
    context_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        c = session.scalars(
            select(ContextScope).where(ContextScope.id == context_id, ContextScope.principal_sub == p.subject)
        ).first()
        if c is None:
            raise not_found("Context")
        if c.revoked_at is None:
            c.revoked_at = utcnow()
            _audit(session, p, tid, "voice.context.revoked", "context_scope", c.id, "Context ingetrokken.")
        return 200, _context_view(c), {}

    return run_idempotent(request, session, p, key, {"id": str(context_id)}, action)


@router.post(
    "/sessions/{session_id}/transcripts/{transcript_id}/intent",
    summary="Intentie bepalen: leesvraag met bron, of hoogstens een voorstel bij de Hub (nooit uitvoeren)",
)
def route_transcript_intent(
    session_id: uuid.UUID,
    transcript_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_session),
    p: Principal = Depends(require_user_context),
    key: uuid.UUID = Depends(idempotency_key),
    tid: str = Depends(trace_id),
) -> JSONResponse:
    def action() -> tuple[int, Any, dict[str, str]]:
        vs = service.owned_session(session, p, session_id, lock=True)
        service.require_active(session, vs)
        t = session.scalars(
            select(Transcript).where(Transcript.id == transcript_id, Transcript.session_id == vs.id)
        ).first()
        if t is None or t.role != "user":
            raise not_found("Transcript")
        token = request.headers.get("Authorization", "").partition(" ")[2].strip()
        caller = intents.HubCaller(request.app.state.hub, request.app.state.hub_link.read_safe().get("hub_url"), token)
        iid = uuid.uuid4()
        out = intents.route_intent(session, vs, p, t, caller, intent_id=iid)
        intents.record(session, vs, t, out, iid)
        _audit(session, p, tid, "voice.intent.routed", "intent", iid, f"Intentie {out.intent_name}: {out.decision}.")
        return (
            201,
            {
                "id": str(iid),
                "intent_name": out.intent_name,
                "decision": out.decision,
                "reason_code": out.reason_code,
                "proposal_ref": out.proposal_ref,
                "message_nl": out.message_nl,
                "answer": out.answer,
                "citations": out.citations,
                "context": out.context,
                "candidates": out.candidates,
                "observed_at": iso(utcnow()),
            },
            {},
        )

    return run_idempotent(request, session, p, key, {"id": str(session_id), "transcript": str(transcript_id)}, action)
