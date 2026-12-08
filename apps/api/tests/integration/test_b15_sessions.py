"""B15-001/002/006 — getypte sessies, transcriptbeheer, toestemming en datatools (S-P5-20).

``stt`` is niet gebouwd (BG-06: Jelly Leon is de spraakproducent); een spraakbeurt geeft na de toestemmingscontrole
``501 capability_unavailable``. Audio wordt nooit opgeslagen.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import inspect, select, text

from search_ai.timeutil import utcnow
from search_ai.voice import service as voice_service
from search_ai.voice.models import Intent, Transcript, TtsJob, VoiceSession
from search_ai.voice.router import CONSENT_TEXT_VERSION
from tests.conftest import FakeHub, idem

pytestmark = pytest.mark.integration

Auth = Callable[..., dict[str, str]]
V = "/voice/v1"


def start(c: Any, auth: Auth, sub: str = "user-a", device: str = "tel-1", **kw: Any) -> dict[str, Any]:
    r = c.post(f"{V}/sessions", json={"device_id": device, **kw}, headers=idem(auth("viewer", sub=sub)))
    assert r.status_code == 201, r.text
    return r.json()


def turn(c: Any, auth: Auth, sid: str, tekst: str = "Waar staat de offerte?", sub: str = "user-a") -> Any:
    return c.post(f"{V}/sessions/{sid}/turns", json={"text": tekst}, headers=idem(auth("viewer", sub=sub)))


def consent(c: Any, auth: Auth, kind: str, sub: str = "user-a", device: str = "tel-1") -> dict[str, Any]:
    body = {"device_id": device, "kind": kind, "consent_text_version": CONSENT_TEXT_VERSION, "bevestiging": True}
    r = c.post(f"{V}/consents", json=body, headers=idem(auth("viewer", sub=sub)))
    assert r.status_code == 201, r.text
    return r.json()


def db(c: Any) -> Any:
    return c.app.state.db.sessions()


def test_typed_turn_works_and_is_scrubbed(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    assert c.get(f"{V}/status", headers=auth("viewer")).json()["capabilities"]["typed_chat"] == "available"
    s = start(c, auth)
    assert s["status"] == "active" and s["input_mode"] == "text"
    r = turn(c, auth, s["id"], "mijn wachtwoord=geheim123 graag")
    assert r.status_code == 201
    t = r.json()
    assert t["origin"] == "typed" and t["confirmed"] is True and "geheim123" not in t["text"]
    assert t["ordinal"] == 1 and turn(c, auth, s["id"]).json()["ordinal"] == 2
    lst = c.get(f"{V}/sessions/{s['id']}/transcripts", headers=auth("viewer", sub="user-a")).json()["items"]
    assert [x["ordinal"] for x in lst] == [1, 2]
    with db(c) as ses:  # standaard 0 dagen: het transcript vervalt uiterlijk met de sessie
        for tr in ses.scalars(select(Transcript)):
            assert tr.expires_at == ses.get(VoiceSession, uuid.UUID(s["id"])).expires_at


def test_idempotency_key_required_and_replayed(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    r = c.post(f"{V}/sessions", json={"device_id": "tel-1"}, headers=auth("viewer"))
    assert r.status_code == 400 and r.json()["code"] == "idempotency_key_required"
    h = idem(auth("viewer", sub="user-a"), key=str(uuid.uuid4()))
    a = c.post(f"{V}/sessions", json={"device_id": "tel-1"}, headers=h)
    b = c.post(
        f"{V}/sessions",
        json={"device_id": "tel-1"},
        headers={**idem(auth("viewer", sub="user-a")), "Idempotency-Key": h["Idempotency-Key"]},
    )
    assert a.json()["id"] == b.json()["id"] and b.headers["Idempotent-Replay"] == "true"
    with db(c) as ses:
        assert len(ses.scalars(select(VoiceSession)).all()) == 1


def test_other_user_gets_404_never_data(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    s = start(c, auth)
    turn(c, auth, s["id"], "privé vraag")
    for method, path, body in (
        ("get", f"/sessions/{s['id']}", None),
        ("get", f"/sessions/{s['id']}/transcripts", None),
        ("post", f"/sessions/{s['id']}/turns", {"text": "inbreker"}),
        ("post", f"/sessions/{s['id']}/end", None),
        ("delete", f"/sessions/{s['id']}", None),
    ):
        for sub, roles in (("user-b", ("viewer",)), ("beheer", ("admin",))):
            h = idem(auth(*roles, sub=sub))
            r = getattr(c, method)(V + path, headers=h, **({"json": body} if body else {}))
            assert r.status_code == 404 and "privé" not in r.text, (method, path, sub, r.status_code)
    assert c.get(f"{V}/sessions", headers=auth("viewer", sub="user-b")).json()["items"] == []
    with db(c) as ses:
        assert ses.scalars(select(Transcript)).all()[0].text == "privé vraag"  # onaangetast


def test_service_token_and_no_role_have_no_access(paired_client: Any, auth: Auth, svc: Callable[..., Any]) -> None:
    r = paired_client.post(f"{V}/sessions", json={"device_id": "x"}, headers=idem(svc()))
    assert r.status_code in (401, 403)


def test_expired_session_is_410_and_housekeeping_cleans(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    s = start(c, auth)
    turn(c, auth, s["id"])
    with db(c) as ses:
        ses.get(VoiceSession, uuid.UUID(s["id"])).expires_at = utcnow() - timedelta(seconds=1)
        ses.commit()
    r = turn(c, auth, s["id"], "nog een")
    assert r.status_code == 410 and r.json()["code"] == "session_ended"
    with db(c) as ses:  # niets verwerkt: de nieuwe tekst is niet opgeslagen; de oude vervalt met de sessie
        assert [t.text for t in ses.scalars(select(Transcript))] == ["Waar staat de offerte?"]
    # tweede sessie: housekeeping sluit af en verwijdert na de bewaartermijn
    s2 = start(c, auth)
    with db(c) as ses:
        vs = ses.get(VoiceSession, uuid.UUID(s2["id"]))
        vs.expires_at = utcnow() - timedelta(seconds=1)
        ses.commit()
        assert voice_service.housekeeping(ses) >= 1
        ses.commit()
        assert ses.get(VoiceSession, vs.id).status == "expired"
        vs.ended_at = utcnow() - timedelta(days=31)
        ses.flush()  # de sessie autoflusht niet
        voice_service.housekeeping(ses)
        ses.commit()
        assert ses.get(VoiceSession, vs.id) is None


def test_speech_turn_requires_consent_then_501_without_stt(paired_client: Any, auth: Auth, fake_hub: FakeHub) -> None:
    c = paired_client
    s = start(c, auth, input_mode="push_to_talk")
    url = f"{V}/sessions/{s['id']}/speech-turns"
    audio = {"content": b"RIFF....nepaudio", "headers": {"Content-Type": "audio/wav"}}

    def post() -> Any:
        h = idem(auth("viewer", sub="user-a"))
        return c.post(url, content=audio["content"], headers={**h, **audio["headers"]})

    r = post()  # zonder toestemming
    assert r.status_code == 403 and r.json()["details"]["reason"] == "toestemming_ontbreekt"
    assert "Typen" in r.json()["message"]
    consent(c, auth, "microphone")
    assert post().status_code == 403  # stt_processing ontbreekt nog
    cs = consent(c, auth, "stt_processing")
    r = post()
    assert r.status_code == 501 and r.json()["code"] == "capability_unavailable"  # stt niet ingesteld
    assert turn(c, auth, s["id"]).status_code == 201  # getypte weg werkt
    # ander apparaat heeft geen toestemming
    s_b = start(c, auth, device="tel-2")
    h = idem(auth("viewer", sub="user-a"))
    assert c.post(f"{V}/sessions/{s_b['id']}/speech-turns", content=b"x", headers=h).status_code == 403
    # intrekken herstelt de 403
    assert c.post(f"{V}/consents/{cs['id']}/revoke", headers=idem(auth("viewer", sub="user-a"))).status_code == 200
    assert post().status_code == 403
    # niets van de audio ergens: geen transcript, geen Hub-verkeer met voorstellen
    with db(c) as ses:
        assert ses.scalars(select(Transcript).where(Transcript.origin == "stt")).all() == []
    assert not [r for r in fake_hub.all_requests if "propos" in r["path"] or "nepaudio" in r["body"]]


def test_consent_validation_and_ownership(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    base = {"device_id": "tel-1", "kind": "microphone", "consent_text_version": CONSENT_TEXT_VERSION}
    h = lambda: idem(auth("viewer", sub="user-a"))  # noqa: E731
    assert c.post(f"{V}/consents", json={**base, "bevestiging": False}, headers=h()).status_code == 422
    assert c.post(f"{V}/consents", json={**base}, headers=h()).status_code == 422
    assert c.post(f"{V}/consents", json={**base, "bevestiging": True, "kind": "alles"}, headers=h()).status_code == 422
    r = c.post(f"{V}/consents", json={**base, "bevestiging": True, "consent_text_version": "oud"}, headers=h())
    assert r.status_code == 409
    old = (utcnow() - timedelta(days=1)).isoformat()
    r = c.post(f"{V}/consents", json={**base, "bevestiging": True, "expires_at": old}, headers=h())
    assert r.status_code == 422
    cs = consent(c, auth, "microphone")
    assert c.get(f"{V}/consents", headers=auth("viewer", sub="user-b")).json()["items"] == []
    assert c.post(f"{V}/consents/{cs['id']}/revoke", headers=idem(auth("viewer", sub="user-b"))).status_code == 404


def test_misrecognised_delete_dataset_stays_text_and_makes_no_action(
    paired_client: Any, auth: Auth, fake_hub: FakeHub
) -> None:
    c = paired_client
    s = start(c, auth)
    with db(c) as ses:  # een herkende (stt) zin zoals de spraakproducent hem later zou aanleveren
        t = Transcript(
            session_id=uuid.UUID(s["id"]),
            ordinal=1,
            role="user",
            origin="stt",
            text="verwijder dataset",
            stt_confidence=0.41,
            expires_at=utcnow() + timedelta(hours=1),
        )
        ses.add(t)
        ses.commit()
        tid = str(t.id)
    before = len(fake_hub.all_requests)
    r = c.post(f"{V}/sessions/{s['id']}/transcripts/{tid}/confirm", headers=idem(auth("viewer", sub="user-a")))
    assert r.status_code == 200 and r.json()["confirmed"] is True and r.json()["text"] == "verwijder dataset"
    with db(c) as ses:
        assert ses.scalars(select(Intent)).all() == []  # geen intent, dus nooit 'proposal_created'
    assert not [x for x in fake_hub.all_requests[before:] if "propos" in x["path"]]
    # bevestigen van een onbekend of vreemd transcript
    r = c.post(f"{V}/sessions/{s['id']}/transcripts/{uuid.uuid4()}/confirm", headers=idem(auth("viewer", sub="user-a")))
    assert r.status_code == 404
    r = c.post(f"{V}/sessions/{s['id']}/transcripts/{tid}/confirm", headers=idem(auth("viewer", sub="user-b")))
    assert r.status_code == 404


def test_delete_session_clears_everything_and_no_audio_anywhere(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    s = start(c, auth)
    other = start(c, auth, device="tel-2")
    turn(c, auth, s["id"])
    turn(c, auth, other["id"])
    with db(c) as ses:
        t = ses.scalars(select(Transcript).where(Transcript.session_id == uuid.UUID(s["id"]))).one()
        ses.add(Intent(session_id=t.session_id, transcript_id=t.id, intent_name="zoek", decision="answered"))
        ses.add(TtsJob(session_id=t.session_id, transcript_id=t.id))
        ses.commit()
    r = c.delete(f"{V}/sessions/{s['id']}", headers=idem(auth("viewer", sub="user-a")))
    assert r.status_code == 200 and r.json()["verwijderd"] is True
    with db(c) as ses:
        sid = uuid.UUID(s["id"])
        for model in (Transcript, Intent, TtsJob):
            assert ses.scalars(select(model).where(model.session_id == sid)).all() == []
        assert ses.get(VoiceSession, sid) is None
        assert len(ses.scalars(select(Transcript)).all()) == 1  # andere sessie blijft
        insp = inspect(ses.connection())
        for table in ("voice_session", "transcript", "intent", "context_scope", "tts_job", "audio_consent"):
            for col in insp.get_columns(table):
                assert type(col["type"]).__name__ not in ("BYTEA", "LargeBinary", "BLOB"), (table, col["name"])
        assert ses.execute(text("SELECT count(*) FROM audit_event WHERE message_nl LIKE '%Waar staat%'")).scalar() == 0
    assert c.get(f"{V}/sessions/{s['id']}", headers=auth("viewer", sub="user-a")).status_code == 404
    # een tweede delete is een gewone 404
    assert c.delete(f"{V}/sessions/{s['id']}", headers=idem(auth("viewer", sub="user-a"))).status_code == 404


def test_end_session_drops_transcripts_unless_retention_and_consent(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    s = start(c, auth)
    turn(c, auth, s["id"])
    r = c.post(f"{V}/sessions/{s['id']}/end", headers=idem(auth("viewer", sub="user-a")))
    assert r.status_code == 200 and r.json()["status"] == "ended"
    with db(c) as ses:
        assert ses.scalars(select(Transcript)).all() == []
    assert turn(c, auth, s["id"]).status_code == 410
    # bewaartermijn > 0 maar zonder toestemming: toch wissen; mét toestemming: bewaren tot de termijn
    with db(c) as ses:
        ses.execute(
            text(
                "INSERT INTO retention (id, scope, keep_days, note_nl, updated_by, updated_at) VALUES (gen_random_uuid(), 'voice_transcript', 7, '', 'test', now())"
            )
        )
        ses.commit()
    try:
        s2 = start(c, auth)
        turn(c, auth, s2["id"])
        c.post(f"{V}/sessions/{s2['id']}/end", headers=idem(auth("viewer", sub="user-a")))
        with db(c) as ses:
            assert ses.scalars(select(Transcript)).all() == []
        s3 = start(c, auth)
        consent(c, auth, "transcript_retention")
        turn(c, auth, s3["id"])
        c.post(f"{V}/sessions/{s3['id']}/end", headers=idem(auth("viewer", sub="user-a")))
        with db(c) as ses:
            rows = ses.scalars(select(Transcript)).all()
            assert len(rows) == 1 and rows[0].expires_at > utcnow() + timedelta(days=6)
        assert (
            c.delete(f"{V}/sessions/{s3['id']}/transcripts", headers=idem(auth("viewer", sub="user-a"))).json()[
                "gewist"
            ]
            == 1
        )
    finally:
        with db(c) as ses:
            ses.execute(text("DELETE FROM retention WHERE scope = 'voice_transcript'"))
            ses.commit()


def test_input_limits(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    s = start(c, auth)
    assert turn(c, auth, s["id"], "").status_code == 422
    assert turn(c, auth, s["id"], "x" * 4001).status_code == 422
    for bad in (
        {"device_id": ""},
        {"device_id": "a", "ttl_s": 5},
        {"device_id": "a", "ttl_s": 10**7},
        {"device_id": "a", "input_mode": "luisteren"},
        {"device_id": "a", "extra": 1},
    ):
        assert c.post(f"{V}/sessions", json=bad, headers=idem(auth("viewer"))).status_code == 422


def test_no_audio_file_in_appdata(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    s = start(c, auth, input_mode="push_to_talk")
    consent(c, auth, "microphone")
    consent(c, auth, "stt_processing")
    c.post(f"{V}/sessions/{s['id']}/speech-turns", content=b"RIFFnepaudio", headers=idem(auth("viewer", sub="user-a")))
    root = c.app.state.settings.data_dir
    for dirpath, _d, files in os.walk(root):
        for f in files:
            assert not f.lower().endswith((".wav", ".mp3", ".ogg", ".webm", ".flac", ".m4a", ".opus")), f
            with open(os.path.join(dirpath, f), "rb") as fh:
                assert b"nepaudio" not in fh.read()


def _text_anywhere(c: Any, needle: str) -> bool:
    """Staat de tekst ergens in de database (alle tabellen, als JSON per rij)?"""
    with db(c) as ses:
        for (tbl,) in ses.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")):
            sql = text(f'SELECT count(*) FROM "{tbl}" t WHERE t::text LIKE :p')  # noqa: S608
            n = ses.execute(sql, {"p": f"%{needle}%"}).scalar()
            if n:
                return True
    return False


def test_transcript_text_gone_from_idempotency_after_delete_and_end(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    needle = "unieketekstvoordelete"
    for afsluiten in ("delete", "end", "clear"):
        s = start(c, auth)
        k = str(uuid.uuid4())
        h = idem(auth("viewer", sub="user-a"), key=k)
        r = c.post(f"{V}/sessions/{s['id']}/turns", json={"text": needle}, headers=h)
        assert r.status_code == 201 and needle in r.text
        assert _text_anywhere(c, needle)
        if afsluiten == "delete":
            assert c.delete(f"{V}/sessions/{s['id']}", headers=idem(auth("viewer", sub="user-a"))).status_code == 200
        elif afsluiten == "end":
            assert c.post(f"{V}/sessions/{s['id']}/end", headers=idem(auth("viewer", sub="user-a"))).status_code == 200
        else:
            assert (
                c.delete(f"{V}/sessions/{s['id']}/transcripts", headers=idem(auth("viewer", sub="user-a"))).status_code
                == 200
            )
        assert not _text_anywhere(c, needle), afsluiten
        if afsluiten != "clear":  # bij clear leeft de sessie nog: dezelfde key is dan gewoon een nieuwe beurt
            r = c.post(f"{V}/sessions/{s['id']}/turns", json={"text": needle}, headers=h)
            assert r.status_code in (404, 410) and needle not in r.text, afsluiten
        c.delete(f"{V}/sessions/{s['id']}", headers=idem(auth("viewer", sub="user-a")))


def test_max_turns_gives_409(paired_client: Any, auth: Auth, monkeypatch: pytest.MonkeyPatch) -> None:
    c = paired_client
    monkeypatch.setattr(voice_service, "MAX_TURNS", 2)
    s = start(c, auth)
    assert turn(c, auth, s["id"]).status_code == 201 and turn(c, auth, s["id"]).status_code == 201
    r = turn(c, auth, s["id"])
    assert r.status_code == 409 and r.json()["code"] == "te_veel_beurten"


def test_consent_expires_at_without_timezone_is_422(paired_client: Any, auth: Auth) -> None:
    body = {"device_id": "tel-1", "kind": "microphone", "consent_text_version": CONSENT_TEXT_VERSION}
    body |= {"bevestiging": True, "expires_at": "2099-01-01T00:00:00"}
    r = paired_client.post(f"{V}/consents", json=body, headers=idem(auth("viewer")))
    assert r.status_code == 422


def test_uppercase_uuid_in_url_is_purged_too(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    needle = "hoofdlettertekstunieks"
    for afsluiten in ("delete", "end"):
        s = start(c, auth)
        sid = s["id"].upper()
        h = idem(auth("viewer", sub="user-a"))
        assert c.post(f"{V}/sessions/{sid}/turns", json={"text": needle}, headers=h).status_code == 201
        with db(c) as ses:
            t = Transcript(
                session_id=uuid.UUID(s["id"]),
                ordinal=99,
                role="user",
                origin="stt",
                text=needle + "stt",
                stt_confidence=0.4,
                expires_at=utcnow() + timedelta(hours=1),
            )
            ses.add(t)
            ses.commit()
            tid = str(t.id)
        hc = idem(auth("viewer", sub="user-a"))
        r = c.post(f"{V}/sessions/{sid}/transcripts/{tid}/confirm", headers=hc)
        assert r.status_code == 200 and needle in r.text
        assert _text_anywhere(c, needle)
        if afsluiten == "delete":
            assert c.delete(f"{V}/sessions/{sid}", headers=idem(auth("viewer", sub="user-a"))).status_code == 200
        else:
            assert c.post(f"{V}/sessions/{sid}/end", headers=idem(auth("viewer", sub="user-a"))).status_code == 200
        assert not _text_anywhere(c, needle), afsluiten
        for url, hh, body in (
            (f"{V}/sessions/{sid}/turns", h, {"text": needle}),
            (f"{V}/sessions/{sid}/transcripts/{tid}/confirm", hc, None),
        ):
            r = c.post(url, json=body, headers=hh) if body else c.post(url, headers=hh)
            assert needle not in r.text, afsluiten
        c.delete(f"{V}/sessions/{s['id']}", headers=idem(auth("viewer", sub="user-a")))


def test_expired_transcripts_leave_idempotency_with_short_retention(paired_client: Any, auth: Auth) -> None:
    c = paired_client
    needle = "kortebewaartermijnunieks"
    with db(c) as ses:
        ses.execute(
            text(
                "INSERT INTO retention (id, scope, keep_days, note_nl, updated_by, updated_at) VALUES (gen_random_uuid(), 'voice_transcript', 1, '', 'test', now())"
            )
        )
        ses.commit()
    try:
        consent(c, auth, "transcript_retention")
        s = start(c, auth)
        assert turn(c, auth, s["id"], needle).status_code == 201
        c.post(f"{V}/sessions/{s['id']}/end", headers=idem(auth("viewer", sub="user-a")))
        assert _text_anywhere(c, needle)
        with db(c) as ses:
            ses.execute(text("UPDATE transcript SET expires_at = now() - interval '1 minute'"))
            voice_service.expire_transcripts(ses)
            ses.commit()
        assert not _text_anywhere(c, needle)
    finally:
        with db(c) as ses:
            ses.execute(text("DELETE FROM retention WHERE scope = 'voice_transcript'"))
            ses.commit()
        c.delete(f"{V}/sessions/{s['id']}", headers=idem(auth("viewer", sub="user-a")))
