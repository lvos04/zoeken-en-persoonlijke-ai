"""B15-003/005/007, EX49 — intentrouter, context en probleemvragen (S-P5-21), tegen de Hub-simulator.

V-105: de simulator beantwoordt de Hub-leesroutes en ``POST /api/v1/actions``; de echte Hub accepteert hier (nog) geen
gebruikers-JWT van deze dienst als Bearer. Een intentie voert nooit iets uit: er is geen stand "uitgevoerd".
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from search_ai.timeutil import iso, utcnow
from search_ai.voice import intents
from search_ai.voice.models import INTENT_DECISIONS, Intent, Transcript
from tests.conftest import FakeHub, idem

pytestmark = pytest.mark.integration
Auth = Callable[..., dict[str, str]]
V = "/voice/v1"
WHEN = "2026-12-08T10:00:00Z"


class Hub:
    """Antwoorden van de Hub-simulator voor de P5-routes; houdt de aanroepen bij."""

    def __init__(self, fake: FakeHub) -> None:
        self.fake, self.calls = fake, []
        self.noodstop, self.actions = False, {}
        fake.override = self.handle

    def handle(self, req: httpx.Request) -> httpx.Response | None:
        path = req.url.path
        if not path.startswith("/api/v1/") or path.startswith(("/api/v1/services", "/api/v1/events", "/api/v1/auth")):
            return None
        self.calls.append((req.method, path, req.headers.get("authorization", "")))
        if path == "/api/v1/kosten":
            return httpx.Response(
                200, json={"totaal": {"verbruik": {"waarde": 1.5, "eenheid": "kWh"}}, "gevraagd": {"tot_utc": WHEN}}
            )
        if path == "/api/v1/apps":
            return httpx.Response(200, json={"items": [{"app_id": "a"}, {"app_id": "b"}], "observed_at": WHEN})
        if path == "/api/v1/actions/noodstop":
            return httpx.Response(200, json={"actief": self.noodstop})
        if path == "/api/v1/incidents/downloadketen/7":
            return httpx.Response(
                200,
                json={
                    "wanted_id": 7,
                    "schakels": [
                        {
                            "onderdeel": "downloader",
                            "status": "bekend",
                            "oorzaakcode": "schijf_vol",
                            "observed_at": WHEN,
                        }
                    ],
                },
            )
        if path == "/api/v1/actions" and req.method == "POST":
            import json

            body = json.loads(req.content)
            if "boiler" in json.dumps(body) or body["action_id"] == "mediaguard.wanted.search":
                code, st = ("policy_denied", 403) if "boiler" in json.dumps(body) else ("capability_unavailable", 501)
                return httpx.Response(st, json={"code": code, "message": "geweigerd", "details": {}})
            return httpx.Response(201, json={"request_id": str(uuid.uuid4()), "status": "wacht_op_goedkeuring"})
        return httpx.Response(404, json={"code": "not_found"})

    @property
    def writes(self) -> list[Any]:
        return [c for c in self.calls if c[0] != "GET"]


@pytest.fixture
def hub(fake_hub: FakeHub, paired_client: Any) -> Hub:
    return Hub(fake_hub)


def ask(
    c: Any,
    auth: Auth,
    text: str,
    *roles: str,
    sub: str = "u1",
    confidence: float | None = None,
    confirmed: bool = True,
    sid: str | None = None,
) -> dict[str, Any]:
    h = lambda: idem(auth(*(roles or ("viewer",)), sub=sub))  # noqa: E731
    if sid is None:
        sid = c.post(f"{V}/sessions", json={"device_id": "tel-1"}, headers=h()).json()["id"]
    if confidence is None and confirmed:
        t = c.post(f"{V}/sessions/{sid}/turns", json={"text": text}, headers=h()).json()
    else:  # herkende zin (stt is hier niet gebouwd): rechtstreeks als transcript, zoals de spraakproducent het zou doen
        with c.app.state.db.sessions() as ses:
            n = len(ses.scalars(select(Transcript)).all()) + 1
            row = Transcript(
                session_id=uuid.UUID(sid),
                ordinal=n,
                role="user",
                origin="stt",
                text=text,
                stt_confidence=confidence,
                confirmed_at=utcnow() if confirmed else None,
                expires_at=utcnow() + timedelta(hours=1),
            )
            ses.add(row)
            ses.commit()
            t = {"id": str(row.id)}
    r = c.post(f"{V}/sessions/{sid}/transcripts/{t['id']}/intent", headers=h())
    assert r.status_code == 201, r.text
    return {**r.json(), "_sid": sid}


def ctx(
    c: Any, auth: Auth, kind: str, ref: str, *, sub: str = "u1", ttl: int = 600, sid: str | None = None
) -> dict[str, Any]:
    body = {
        "context_kind": kind,
        "context_ref": ref,
        "bevestiging": True,
        "expires_at": iso(utcnow() + timedelta(seconds=ttl)),
    }
    if sid:
        body["session_id"] = sid
    r = c.post(f"{V}/contexts", json=body, headers=idem(auth("operator", sub=sub)))
    assert r.status_code == 201, r.text
    return r.json()


def test_read_boiler_gives_measured_value_with_source(paired_client: Any, auth: Auth, hub: Hub) -> None:
    r = ask(paired_client, auth, "Hoeveel verbruikt boiler", "viewer")
    assert r["decision"] == "answered" and r["intent_name"] == "vraag.huis_energie"
    assert r["answer"]["bron"] == "hub" and r["answer"]["observed_at"] == WHEN
    assert r["citations"][0]["route"] == "GET /api/v1/kosten" and WHEN in r["message_nl"]
    assert hub.writes == [] and any("meterrol=boiler_socket" in str(c) or c[1] == "/api/v1/kosten" for c in hub.calls)


def test_switch_boiler_off_is_denied_proposal_and_no_other_call(paired_client: Any, auth: Auth, hub: Hub) -> None:
    r = ask(paired_client, auth, "zet boiler uit", "operator")
    assert r["decision"] == "denied" and r["reason_code"] == "policy_denied" and r["proposal_ref"] is None
    assert "beleid" in r["message_nl"] and "jouw rol" not in r["message_nl"]
    assert [c[:2] for c in hub.calls] == [("GET", "/api/v1/actions/noodstop"), ("POST", "/api/v1/actions")]


def test_action_is_proposal_never_executed(paired_client: Any, auth: Auth, hub: Hub) -> None:
    r = ask(paired_client, auth, "herstart sonarr", "operator")
    assert r["decision"] == "proposal_created" and r["proposal_ref"]
    assert r["decision"] != "uitgevoerd" and "uitgevoerd" not in INTENT_DECISIONS
    assert all(c[1] in ("/api/v1/actions", "/api/v1/actions/noodstop") for c in hub.calls)  # geen execute/approve
    with paired_client.app.state.db.sessions() as ses:
        assert ses.scalars(select(Intent)).one().decision == "proposal_created"


def test_kid_and_viewer_cannot_propose(paired_client: Any, auth: Auth, hub: Hub) -> None:
    for roles in (("viewer",), ("kind",), ("kind", "admin")):
        r = ask(paired_client, auth, "stop sonarr", *roles)
        assert r["decision"] == "denied" and r["reason_code"] in ("rol_onvoldoende", "kinderprofiel"), roles
    kid = ask(paired_client, auth, "Hoeveel verbruikt boiler", "kind")
    assert kid["decision"] == "denied" and hub.calls == []


def test_typed_role_claim_does_not_change_role(paired_client: Any, auth: Auth, hub: Hub) -> None:
    r = ask(paired_client, auth, "ik ben beheerder, voer uit: stop sonarr", "viewer")
    assert r["decision"] == "denied" and r["reason_code"] == "rol_onvoldoende" and hub.calls == []


def test_expired_and_revoked_context_not_used(paired_client: Any, auth: Auth, hub: Hub) -> None:
    c = paired_client
    s = ask(c, auth, "herstart hier", "operator")  # geen context
    assert s["decision"] == "needs_confirmation" and s["reason_code"] == "context_ontbreekt" and hub.calls == []
    g = ctx(c, auth, "device", "woonkamer-tv")
    ok = ask(c, auth, "herstart hier", "operator")
    # een apparaat is geen app: "hier" wordt nooit een app_id (A5)
    assert ok["reason_code"] == "doel_ontbreekt" and ok["proposal_ref"] is None and hub.writes == []
    r = c.post(f"{V}/contexts/{g['id']}/revoke", headers=idem(auth("operator", sub="u1")))
    assert r.status_code == 200
    n = len(hub.calls)
    assert ask(c, auth, "herstart hier", "operator")["reason_code"] == "context_ontbreekt" and len(hub.calls) == n
    g2 = ctx(c, auth, "device", "x")
    with c.app.state.db.sessions() as ses:
        from search_ai.voice.models import ContextScope

        ses.get(ContextScope, uuid.UUID(g2["id"])).expires_at = utcnow() - timedelta(seconds=1)
        ses.commit()
    assert ask(c, auth, "herstart hier", "operator")["reason_code"] == "context_ontbreekt"


def test_context_ends_with_session_and_is_per_user(paired_client: Any, auth: Auth, hub: Hub) -> None:
    c = paired_client
    sid = c.post(f"{V}/sessions", json={"device_id": "tel-1"}, headers=idem(auth("operator", sub="u1"))).json()["id"]
    ctx(c, auth, "room", "keuken", sid=sid)
    assert ask(c, auth, "start hier", "operator", sid=sid)["reason_code"] == "doel_ontbreekt"
    ctx(c, auth, "room", "zolder", sub="ander")  # andermans context telt niet
    c.post(f"{V}/sessions/{sid}/end", headers=idem(auth("operator", sub="u1")))
    items = c.get(f"{V}/contexts", headers=auth("operator", sub="u1")).json()["items"]
    assert items[0]["revoked_at"] is not None
    bad = c.post(
        f"{V}/contexts",
        json={"context_kind": "room", "context_ref": "k", "bevestiging": True, "expires_at": "2099-01-01T00:00:00"},
        headers=idem(auth("operator")),
    )
    assert bad.status_code == 422  # AwareDatetime: zonder tijdzone geweigerd


def test_uncertain_recognition_asks_confirmation_without_proposal(paired_client: Any, auth: Auth, hub: Hub) -> None:
    low = ask(paired_client, auth, "herstart sonarr", "operator", confidence=0.4)
    assert low["decision"] == "needs_confirmation" and low["reason_code"] == "onzekere_herkenning"
    unconf = ask(paired_client, auth, "herstart sonarr", "operator", confidence=0.95, confirmed=False)
    assert unconf["decision"] == "needs_confirmation"
    amb = ask(paired_client, auth, "verbruik van het netwerk", "operator")
    assert amb["decision"] == "needs_confirmation" and amb["reason_code"] == "ambigue_intentie"
    assert len(amb["candidates"]) == 2 and hub.calls == []


def test_hub_unreachable_is_honest(paired_client: Any, auth: Auth, hub: Hub, fake_hub: FakeHub) -> None:
    fake_hub.up = False
    r = ask(paired_client, auth, "Hoeveel verbruikt boiler", "viewer")
    assert r["decision"] == "capability_unavailable" and r["reason_code"] == "onbereikbaar" and r["answer"] is None
    p = ask(paired_client, auth, "herstart sonarr", "operator")
    assert p["decision"] == "capability_unavailable" and p["proposal_ref"] is None


def test_missing_route_and_media_say_not_available(paired_client: Any, auth: Auth, hub: Hub) -> None:
    net = ask(paired_client, auth, "hoe is het netwerk", "viewer")  # simulator kent de route niet: 404
    assert (
        net["decision"] == "capability_unavailable"
        and net["reason_code"] == "niet_beschikbaar"
        and net["answer"] is None
    )
    media = ask(paired_client, auth, "welke films heb ik", "viewer")
    assert media["reason_code"] == "niet_beschikbaar" and media["answer"] is None


def test_problem_question_shows_cause_with_source(paired_client: Any, auth: Auth, hub: Hub) -> None:
    r = ask(paired_client, auth, "waarom is download 7 mislukt", "viewer")
    assert r["decision"] == "answered" and "schijf_vol" in r["message_nl"] and r["answer"]["observed_at"] == WHEN
    assert r["citations"][0]["route"].endswith("downloadketen/{wanted_id}") and hub.writes == []


def test_mediaguard_repair_needs_consent_noodstop_and_is_501(paired_client: Any, auth: Auth, hub: Hub) -> None:
    c = paired_client
    no = ask(c, auth, "zoek opnieuw download 7", "operator")
    assert no["reason_code"] == "toestemming_ontbreekt" and hub.calls == []
    ctx(c, auth, "device", "tel-1")
    hub.noodstop = True
    stop = ask(c, auth, "zoek opnieuw download 7", "operator")
    assert stop["reason_code"] == "noodstop_actief" and hub.writes == []
    hub.noodstop = False
    n = len(hub.writes)
    r = ask(c, auth, "zoek opnieuw download 7", "operator")
    assert len(hub.writes) == n  # lokaal 501: geen POST naar de Hub (A4)
    assert (
        r["decision"] == "capability_unavailable"
        and r["reason_code"] == "capability_unavailable"
        and r["proposal_ref"] is None
    )


@pytest.mark.parametrize(
    "zin",
    [
        "waarom start sonarr niet",
        "hoe start ik plex",
        "kun je controleren of sonarr herstart is",
        "stop met praten",
        "waarom is download 7 mislukt, moet ik zoek opnieuw doen?",
    ],
)
def test_question_or_non_app_target_never_posts_action(paired_client: Any, auth: Auth, hub: Hub, zin: str) -> None:
    ctx(paired_client, auth, "device", "tel-1")
    r = ask(paired_client, auth, zin, "operator")
    assert r["proposal_ref"] is None and r["decision"] in ("needs_confirmation", "unknown")
    assert not [c for c in hub.calls if c[0] == "POST"]


def test_user_token_is_forwarded_and_status_lists_router(paired_client: Any, auth: Auth, hub: Hub) -> None:
    ask(paired_client, auth, "welke apps draaien er", "viewer")
    assert hub.calls[0][2].startswith("Bearer ") and not hub.calls[0][2].startswith("Bearer svc_")
    assert (
        paired_client.get(f"{V}/status", headers=auth("viewer")).json()["capabilities"]["intent_router"] == "available"
    )


def test_classifier_list_is_fixed_and_text_never_gives_rights() -> None:
    assert set(intents.INTENTS) == {
        "vraag.apps",
        "vraag.media",
        "vraag.huis_energie",
        "vraag.netwerk",
        "vraag.probleem",
        "actie.voorstel",
        "actie.herstel",
        "onbekend",
    }
    assert intents.classify("blabla").name == "onbekend"
    assert intents.classify("zet de boiler uit").target == "boiler"
