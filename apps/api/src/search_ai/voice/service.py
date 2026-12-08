"""Sessies, toestemming en opschonen voor B15 (S-P5-20). Geen audio: alleen tekst en status."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from ..errors import ApiError, not_found
from ..models import IdempotencyRecord
from ..search.retention import keep_days
from ..security.auth import Principal
from ..timeutil import utcnow
from .models import AudioConsent, ContextScope, Transcript, VoiceSession

MAX_TURNS = 500


def owned_session(session: Session, principal: Principal, session_id: uuid.UUID, *, lock: bool = False) -> VoiceSession:
    """Alleen de eigenaar ziet een sessie; een ander (ook een beheerder) krijgt 404, nooit gegevens."""
    stmt = select(VoiceSession).where(VoiceSession.id == session_id, VoiceSession.principal_sub == principal.subject)
    row = session.scalars(stmt.with_for_update() if lock else stmt).first()
    if row is None:
        raise not_found("Sessie")
    return row


def has_consent(session: Session, principal: Principal, device_id: str, kind: str) -> bool:
    now = utcnow()
    stmt = select(func.count()).where(
        AudioConsent.principal_sub == principal.subject,
        AudioConsent.device_id == device_id,
        AudioConsent.kind == kind,
        AudioConsent.granted.is_(True),
        AudioConsent.revoked_at.is_(None),
        or_(AudioConsent.expires_at.is_(None), AudioConsent.expires_at > now),
    )
    return bool(session.scalar(stmt))


def require_active(session: Session, vs: VoiceSession) -> None:
    """Een verlopen of beëindigde sessie verwerkt niets meer (410)."""
    now = utcnow()
    if vs.status == "active" and vs.expires_at <= now:
        finish(session, vs, "expired", "verlopen")
    if vs.status != "active":
        raise ApiError(410, "session_ended", "Deze sessie is verlopen of beëindigd; start een nieuwe sessie.")


def purge_idempotency(session: Session, principal_sub: str, session_id: uuid.UUID) -> None:
    """Idempotency-antwoorden van beurten en bevestigingen bevatten transcripttekst: mee wissen met de transcripten.

    Het opgeslagen pad is letterlijk wat de client stuurde (hoofdletters, zonder streepjes, ``urn:uuid:``), dus de
    UUID in het pad wordt geparst en vergeleken in plaats van als tekst."""
    rows = session.execute(
        select(IdempotencyRecord.key, IdempotencyRecord.path).where(
            IdempotencyRecord.principal == f"user:{principal_sub}",
            IdempotencyRecord.path.like("/voice/v1/sessions/%"),
        )
    )
    keys = []
    for key, path in rows:
        try:
            if uuid.UUID(path.split("/")[4]) == session_id:
                keys.append(key)
        except (ValueError, IndexError):
            continue
    if keys:
        session.execute(
            delete(IdempotencyRecord).where(
                IdempotencyRecord.principal == f"user:{principal_sub}", IdempotencyRecord.key.in_(keys)
            )
        )


def expire_transcripts(session: Session) -> int:
    """Worker: verlopen transcripten wissen, samen met hun idempotency-antwoorden (korte bewaartermijn met toestemming)."""
    now = utcnow()
    pairs = session.execute(
        select(VoiceSession.principal_sub, VoiceSession.id)
        .join(Transcript, Transcript.session_id == VoiceSession.id)
        .where(Transcript.expires_at <= now)
        .distinct()
    ).all()
    for sub, sid in pairs:
        purge_idempotency(session, sub, sid)
    res = session.execute(delete(Transcript).where(Transcript.expires_at <= now))
    return int(getattr(res, "rowcount", 0) or 0)


def finish(session: Session, vs: VoiceSession, status: str, reason: str) -> None:
    """Sessie afsluiten. Transcripten verdwijnen direct (bewaartermijn 0, standaard) of krijgen een vervaldatum, maar
    alleen met toestemming ``transcript_retention`` voor dit apparaat."""
    now = utcnow()
    vs.status, vs.ended_at, vs.end_reason = status, now, reason
    session.execute(  # einde van de sessie maakt de context van die sessie direct ongeldig (B15-005)
        update(ContextScope)
        .where(ContextScope.session_id == vs.id, ContextScope.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    days = keep_days(session, "voice_transcript")
    if days > 0 and has_consent_by_sub(session, vs):
        session.execute(
            update(Transcript).where(Transcript.session_id == vs.id).values(expires_at=now + timedelta(days=days))
        )
    else:
        session.execute(delete(Transcript).where(Transcript.session_id == vs.id))
        purge_idempotency(session, vs.principal_sub, vs.id)


def has_consent_by_sub(session: Session, vs: VoiceSession) -> bool:
    p = Principal(kind="user", subject=vs.principal_sub)
    return has_consent(session, p, vs.device_id, "transcript_retention")


def housekeeping(session: Session) -> int:
    """Worker: verlopen sessies afsluiten en oude sessies verwijderen (transcripten en TTS-rijen gaan mee)."""
    now = utcnow()
    n = 0
    for vs in session.scalars(
        select(VoiceSession).where(VoiceSession.status == "active", VoiceSession.expires_at <= now)
    ):
        finish(session, vs, "expired", "verlopen")
        n += 1
    cutoff = now - timedelta(days=keep_days(session, "voice_session"))
    old = select(VoiceSession).where(VoiceSession.status != "active", VoiceSession.ended_at <= cutoff)
    for vs in session.scalars(old):
        purge_idempotency(session, vs.principal_sub, vs.id)
    res = session.execute(delete(VoiceSession).where(VoiceSession.status != "active", VoiceSession.ended_at <= cutoff))
    return n + int(getattr(res, "rowcount", 0) or 0)
