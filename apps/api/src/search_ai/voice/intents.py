"""Smalle intentrouter (B15-003/005/007, S-P5-21). Regelgebaseerd, vaste lijst (ADR-0025), geen taalmodel.

Harde grenzen:
- Een vraag of intentie voert **nooit** zelf iets uit. Een handeling is hoogstens een voorstel bij de Hub
  (``POST /api/v1/actions``); het beleid van de Hub beslist. Deze module kent geen stand "uitgevoerd".
- De rol komt uitsluitend uit de Hub-JWT (``Principal``), nooit uit de tekst of de sessie.
- Leesantwoorden komen uit echte Hub-leesroutes met bron en meettijd; ontbreekt de route of is de Hub weg, dan
  een eerlijke melding (``niet_beschikbaar`` / ``onbereikbaar``), nooit een verzonnen antwoord.
- Onzekere herkenning (STT onbevestigd of lage zekerheid, of twee mogelijke intenties) vraagt eerst om bevestiging
  en doet nog **geen** Hub-aanroep (EX49).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..hubclient import HubClient
from ..security.auth import Principal
from ..timeutil import iso, utcnow
from .models import ContextScope, Intent, Transcript, VoiceSession

MIN_STT_CONFIDENCE = 0.8
HUB_RESPONSE_MAX = 1_000_000

# De volledige vaste lijst (ADR-0025). Naam -> (soort, Hub-route of None als er geen leesroute is).
INTENTS: dict[str, tuple[str, str | None]] = {
    "vraag.apps": ("lezen", "GET /api/v1/apps"),
    "vraag.media": ("lezen", None),  # Hub-route vereist een koppeling-ID die een gebruiker niet kan opvragen
    "vraag.huis_energie": ("lezen", "GET /api/v1/kosten"),
    "vraag.netwerk": ("lezen", "GET /api/v1/monitoring/health"),
    "vraag.probleem": ("lezen", "GET /api/v1/incidents/downloadketen/{wanted_id} | GET /api/v1/incidents"),
    "actie.voorstel": ("voorstel", "POST /api/v1/actions"),
    "actie.herstel": ("voorstel", "POST /api/v1/actions"),
    "onbekend": ("geen", None),
}
ACTION_IDS = {"herstart": "app.restart", "stop": "app.stop", "start": "app.start"}

_TOPICS: dict[str, re.Pattern[str]] = {
    "vraag.apps": re.compile(r"\b(apps?|container|containers|versie|draait|draaien)\b"),
    "vraag.media": re.compile(r"\b(films?|series?|media|jellyfin|bibliotheek|afleveringen)\b"),
    "vraag.huis_energie": re.compile(r"\b(verbruik\w*|stroom|energie|kwh|kosten|boiler|airco|woning|huis)\b"),
    "vraag.netwerk": re.compile(r"\b(netwerk|wifi|internet|dns|router|vpn|verbinding)\b"),
    "vraag.probleem": re.compile(r"\b(waarom|mislukt|mislukte|fout|storing|probleem|kapot|werkt\s+niet)\b"),
}
_VERB = re.compile(
    r"\b(?:(zet|schakel)\s+(?P<obj1>.+?)\s+(?P<st>aan|uit)|(?P<v>herstart|restart|start|stop)\s+(?P<obj2>.+))"
)
_HERSTEL = re.compile(r"\b(zoek\s+opnieuw|herzoek|herstel(?:\s+de)?\s+download)\b")
_WANTED = re.compile(r"\b(?:download|wanted)\s*#?\s*(?P<id>\d{1,18})\b|\b#(?P<id2>\d{1,18})\b")
_ARTICLES = {"de", "het", "een", "mijn", "alle", "app", "naar"}
# Voornaamwoorden, voorzetsels en bijwoorden zijn nooit een appnaam (EX49: geen voorstel met een verzonnen doel).
_STOP = {
    "ik",
    "je",
    "jij",
    "u",
    "we",
    "wij",
    "ze",
    "zij",
    "hij",
    "het",
    "de",
    "een",
    "niet",
    "wel",
    "met",
    "is",
    "op",
    "in",
    "aan",
    "uit",
    "te",
    "voor",
    "van",
    "naar",
    "om",
    "er",
    "dit",
    "dat",
    "die",
    "dan",
    "nog",
    "maar",
}
_QUESTION = re.compile(r"\?|\b(waarom|hoe|kun|kan|of|wat|moet|welke|wie|waar|wanneer)\b")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
_HERE = re.compile(r"\b(hier|deze\s+kamer|dit\s+apparaat|in\s+de\s+kamer)\b")
_METERS = (("boiler", "boiler_socket"), ("airco", "airco_outdoor"), ("nas", "nas_host"))


@dataclass
class Classified:
    name: str
    candidates: list[str] = field(default_factory=list)
    verb: str | None = None  # start | stop | herstart
    target: str | None = None
    wanted_id: int | None = None
    meter: str = "p1_net"
    here: bool = False


@dataclass
class Outcome:
    decision: str  # een waarde uit models.INTENT_DECISIONS; nooit "uitgevoerd"
    intent_name: str
    message_nl: str
    reason_code: str | None = None
    proposal_ref: str | None = None
    answer: dict[str, Any] | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    context: list[dict[str, str]] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)


def _clean_target(raw: str) -> str | None:
    words = [w for w in re.split(r"\s+", raw.strip()) if w and w not in _ARTICLES]
    slug = words[0].strip(".,!?") if words else ""
    return slug if _SLUG.fullmatch(slug) and slug not in _STOP else None


def classify(text: str) -> Classified:
    """Regels op de (geschoonde) tekst. De tekst bepaalt alleen *welke* intentie; nooit een rol of recht."""
    t = " ".join(text.lower().split())
    here = bool(_HERE.search(t))
    wanted = _WANTED.search(t)
    wanted_id = int(wanted.group("id") or wanted.group("id2")) if wanted else None
    herstel = bool(_HERSTEL.search(t)) and wanted_id is not None
    m = _VERB.search(t)
    if (herstel or m) and (_QUESTION.search(t) or _TOPICS["vraag.probleem"].search(t)):
        # een vraag of probleemvraag is nooit een voorstel zonder bevestiging (EX49)
        return Classified(
            "onbekend", candidates=sorted({"actie.herstel" if herstel else "actie.voorstel", "vraag.probleem"})
        )
    if herstel:
        return Classified("actie.herstel", wanted_id=wanted_id, here=here)
    if m:
        if m.group("st"):
            verb, obj = ("start" if m.group("st") == "aan" else "stop"), m.group("obj1")
        else:
            verb, obj = ("herstart" if m.group("v") in ("herstart", "restart") else m.group("v")), m.group("obj2")
        target = _clean_target(obj)
        if _HERE.fullmatch(obj.strip()) or (target is None and here):
            return Classified("actie.voorstel", verb=verb, here=True)
        return Classified("actie.voorstel", verb=verb, target=target, here=here)
    hits = [name for name, rx in _TOPICS.items() if rx.search(t)]
    if "vraag.probleem" in hits:  # een probleemvraag omvat de onderwerpen apps en netwerk
        hits = [h for h in hits if h not in ("vraag.apps", "vraag.netwerk")]
    if not hits:
        return Classified("onbekend")
    if len(hits) > 1:
        return Classified("onbekend", candidates=sorted(hits))
    meter = next((m for key, m in _METERS if key in t), "p1_net")
    return Classified(hits[0], wanted_id=wanted_id, meter=meter, here=here)


def active_scopes(session: Session, p: Principal, vs: VoiceSession) -> list[ContextScope]:
    """Alleen een toegekende, niet-ingetrokken, niet-verlopen scope van deze gebruiker (en deze sessie)."""
    now = utcnow()
    rows = session.scalars(
        select(ContextScope).where(
            ContextScope.principal_sub == p.subject,
            ContextScope.revoked_at.is_(None),
            ContextScope.expires_at > now,
        )
    )
    return [c for c in rows if c.session_id in (None, vs.id)]


def _meettijd(payload: Any) -> str | None:
    """Eerste ``observed_at`` (of ``tot_utc``) in het Hub-antwoord; ``None`` als de Hub er geen meldt."""
    stack = [payload]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            for key in ("observed_at", "tot_utc"):
                if isinstance(cur.get(key), str):
                    return str(cur[key])
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur[:20])
    return None


def _unavailable(name: str, code: str, why: str, route: str | None = None) -> Outcome:
    """Eerlijke melding: ``code`` is ``niet_beschikbaar`` of ``onbereikbaar``; nooit een verzonnen antwoord."""
    return Outcome(
        "capability_unavailable",
        name,
        f"{'Niet beschikbaar' if code == 'niet_beschikbaar' else 'Hub onbereikbaar'}: {why}",
        reason_code=code,
        citations=[{"bron": "hub", "route": route, "observed_at": None}] if route else [],
    )


class HubCaller:
    """Eén aanroep naar de Hub met het token van de gebruiker (zoals de dienst het zelf kreeg; nooit een rol uit tekst)."""

    def __init__(self, hub: HubClient, base_url: str | None, token: str) -> None:
        self.hub, self.base_url, self.token = hub, base_url, token

    def call(self, method: str, path: str, *, json: Any = None, idem: uuid.UUID | None = None) -> tuple[str, int, Any]:
        """→ (``ok`` | ``onbereikbaar`` | ``fout``, statuscode, JSON of ``None``)."""
        if not self.base_url:
            return "onbereikbaar", 0, None
        headers = {"Authorization": f"Bearer {self.token}"}
        if idem is not None:
            headers["Idempotency-Key"] = str(idem)
        try:
            resp = self.hub.request(method, self.base_url, path, json=json, headers=headers, attempts=1)
        except (httpx.HTTPError, OSError):
            return "onbereikbaar", 0, None
        if len(resp.content) > HUB_RESPONSE_MAX:
            return "fout", 502, None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code in range(200, 300):
            return "ok", resp.status_code, body
        return ("onbereikbaar" if resp.status_code in (502, 503, 504) else "fout"), resp.status_code, body


def _read(call: HubCaller, name: str, path: str, route: str, summary: Any) -> Outcome:
    state, status, body = call.call("GET", path)
    if state == "onbereikbaar":
        return _unavailable(name, "onbereikbaar", "de Hub antwoordt niet; er is geen gegeven opgehaald.", route)
    if state == "fout":
        why = {401: "de Hub weigert dit token", 403: "de Hub weigert deze rol", 404: "de Hub kent deze route niet"}.get(
            status, f"de Hub antwoordde met status {status}"
        )
        return _unavailable(name, "niet_beschikbaar", f"{why}; er is geen gegeven opgehaald.", route)
    when = _meettijd(body)
    cite = {"bron": "hub", "route": route, "observed_at": when}
    return Outcome(
        "answered",
        name,
        summary(body) + (f" (bron: Hub, gemeten {when})" if when else " (bron: Hub, meettijd onbekend)"),
        answer={"data": body, "bron": "hub", "observed_at": when},
        citations=[cite],
    )


def _count(body: Any, label: str) -> str:
    items = body.get("items") if isinstance(body, dict) else None
    return f"{len(items)} {label}" if isinstance(items, list) else f"Antwoord van de Hub over {label}"


def _answer_read(c: Classified, call: HubCaller) -> Outcome:
    name = c.name
    if name == "vraag.apps":
        return _read(call, name, "/api/v1/apps?limit=20", "GET /api/v1/apps", lambda b: _count(b, "apps gevonden"))
    if name == "vraag.huis_energie":
        path = f"/api/v1/kosten?datum={date.today().isoformat()}&periode=dag&meterrol={c.meter}"
        return _read(call, name, path, "GET /api/v1/kosten", lambda b: f"Verbruik vandaag ({c.meter}): {_totaal(b)}")
    if name == "vraag.netwerk":
        return _read(
            call,
            name,
            "/api/v1/monitoring/health",
            "GET /api/v1/monitoring/health",
            lambda b: _count(b, "waarnemingen"),
        )
    if name == "vraag.probleem":
        if c.wanted_id is not None:
            route = "GET /api/v1/incidents/downloadketen/{wanted_id}"
            out = _read(call, name, f"/api/v1/incidents/downloadketen/{c.wanted_id}", route, _oorzaak)
            if out.decision == "answered":  # herstel is alleen een voorbeeld; het voorstel loopt via actie.herstel
                out.message_nl += f" Herstel kan alleen als voorstel: zeg 'zoek opnieuw download {c.wanted_id}'."
            return out
        return _read(
            call,
            name,
            "/api/v1/incidents?status=actief&limit=5",
            "GET /api/v1/incidents",
            lambda b: _count(b, "actieve incidenten"),
        )
    return _unavailable(
        name, "niet_beschikbaar", "de Hub heeft geen leesroute voor mediagegevens zonder koppeling-ID.", None
    )


def _totaal(body: Any) -> str:
    tot = body.get("totaal") if isinstance(body, dict) else None
    verbruik = tot.get("verbruik") if isinstance(tot, dict) else None
    return f"{verbruik}" if verbruik is not None else "geen meetwaarde in het antwoord"


def _oorzaak(body: Any) -> str:
    schakels = body.get("schakels") if isinstance(body, dict) else None
    if not isinstance(schakels, list):
        return "Geen schakels in het antwoord van de Hub"
    bad = [s for s in schakels if isinstance(s, dict) and (s.get("oorzaakcode") or s.get("status") == "onbekend")]
    if not bad:
        return "De Hub meldt geen oorzaak in de schakels"
    s = bad[0]
    return f"Oorzaak: {s.get('oorzaakcode') or 'onbekend'} bij {(s.get('onderdeel') or 'een schakel')}"


def _propose(
    c: Classified, call: HubCaller, p: Principal, name: str, intent_id: uuid.UUID, target: dict[str, Any], action: str
) -> Outcome:
    state, status, body = call.call(
        "POST",
        "/api/v1/actions",
        json={
            "action_id": action,
            "target": target,
            "parameters": {},
            "reason": "Voorstel uit een getypte of gesproken vraag; de Hub beslist.",
            "actor": {"type": "user", "id": p.subject},
        },
        idem=intent_id,
    )
    route = "POST /api/v1/actions"
    cite = [{"bron": "hub", "route": route, "observed_at": iso(utcnow())}]
    if state == "onbereikbaar":
        return _unavailable(name, "onbereikbaar", "de Hub antwoordt niet; er is niets voorgesteld.", route)
    code = body.get("code") if isinstance(body, dict) else None
    if state == "ok":
        ref = body.get("request_id") if isinstance(body, dict) else None
        if not isinstance(ref, str) or not ref:
            return _unavailable(name, "niet_beschikbaar", "de Hub gaf geen voorstelnummer terug.", route)
        return Outcome(
            "proposal_created",
            name,
            "Voorstel ingediend bij de Hub; er is niets uitgevoerd. De Hub beslist en goedkeuring gebeurt daar.",
            proposal_ref=ref[:200],
            citations=cite,
        )
    if status == 501 or code == "capability_unavailable":
        return Outcome(
            "capability_unavailable",
            name,
            "Niet beschikbaar: deze handeling is nog niet beschikbaar in de Hub; er is niets voorgesteld.",
            reason_code="capability_unavailable",
            citations=cite,
        )
    policy = isinstance(code, str) and (code in ("actie_geweigerd", "policy_denied") or "verboden" in code)
    if status == 401 or (status == 403 and not policy):
        return Outcome(
            "denied",
            name,
            "De Hub weigert dit voorstel voor jouw rol; er is niets uitgevoerd.",
            reason_code=str(code or "hub_weigert_rol")[:80],
            citations=cite,
        )
    return Outcome(
        "denied",
        name,
        f"Voorstel geweigerd door het beleid van de Hub ({code or status}); er is niets uitgevoerd.",
        reason_code=str(code or f"hub_status_{status}")[:80],
        citations=cite,
    )


def route_intent(
    session: Session,
    vs: VoiceSession,
    p: Principal,
    t: Transcript,
    call: HubCaller,
    *,
    intent_id: uuid.UUID,
) -> Outcome:
    """Bepaal de uitkomst voor één bevestigd transcript. Volgorde: herkenning → ambiguïteit/bevestiging → rol →
    context → Hub. Pas na alle controles volgt (hoogstens) een Hub-aanroep."""
    c = classify(t.text)
    if c.name == "onbekend" and c.candidates:
        return Outcome(
            "needs_confirmation",
            "onbekend",
            "Ik herken twee mogelijke vragen. Zeg welke je bedoelt; er is nog niets opgehaald of voorgesteld.",
            reason_code="ambigue_intentie",
            candidates=c.candidates,
        )
    if c.name == "onbekend":
        return Outcome(
            "unknown", "onbekend", "Dat begrijp ik niet. Vraag bijvoorbeeld naar apps, verbruik of een probleem."
        )
    unsure = t.confirmed_at is None or (t.stt_confidence is not None and t.stt_confidence < MIN_STT_CONFIDENCE)
    if unsure:
        return Outcome(
            "needs_confirmation",
            c.name,
            f'Bedoel je: "{t.text}"? Bevestig de tekst eerst; er is nog niets opgehaald of voorgesteld.',
            reason_code="onzekere_herkenning",
        )
    if p.is_kid:  # de rol komt uit de Hub-JWT; een kinderprofiel krijgt geen Hub-gegevens en geen voorstellen
        return Outcome("denied", c.name, "Dit is niet beschikbaar voor een kinderprofiel.", reason_code="kinderprofiel")
    kind = INTENTS[c.name][0]
    if kind == "voorstel" and not p.has_any({"admin", "operator"}):
        return Outcome(
            "denied",
            c.name,
            "Voor het indienen van een voorstel is de rol operator of beheerder nodig (uit je Hub-aanmelding).",
            reason_code="rol_onvoldoende",
        )
    scopes = active_scopes(session, p, vs)
    ctx = [{"kind": s.context_kind, "ref": s.context_ref} for s in scopes]
    target = c.target
    if c.here:
        scope = next((s for s in scopes if s.context_kind in ("device", "room")), None)
        if scope is None:
            return Outcome(
                "needs_confirmation",
                c.name,
                "Ik mag hier geen kamer of apparaat uit afleiden: er is geen actieve, toegestane context. "
                "Geef eerst toestemming of noem het doel.",
                reason_code="context_ontbreekt",
            )
        if target is None:  # een kamer of apparaat is geen app: er bestaat geen app-scope, dus nooit als app_id
            return Outcome(
                "unknown",
                c.name,
                "Een kamer of apparaat is geen app. Noem de naam van de app; er is niets voorgesteld.",
                reason_code="doel_ontbreekt",
                context=ctx,
            )
    if c.name == "actie.herstel" and not any(
        s.context_kind == "device" and s.context_ref == vs.device_id for s in scopes
    ):
        return Outcome(
            "denied",
            c.name,
            "Voor opnieuw zoeken is een actieve toestemming voor dit apparaat nodig; er is niets voorgesteld.",
            reason_code="toestemming_ontbreekt",
        )
    if kind == "voorstel":
        stop = call.call("GET", "/api/v1/actions/noodstop")
        if stop[0] != "ok":
            return _unavailable(
                c.name,
                "onbereikbaar" if stop[0] == "onbereikbaar" else "niet_beschikbaar",
                "de noodstop-stand is niet te lezen; er is niets voorgesteld.",
                "GET /api/v1/actions/noodstop",
            )
        if isinstance(stop[2], dict) and stop[2].get("actief"):
            return Outcome(
                "denied", c.name, "De noodstop staat aan; er wordt niets voorgesteld.", reason_code="noodstop_actief"
            )
        if c.name == "actie.herstel":  # lokaal 501 tot Δ-CONTRACT-MG: geen schrijfaanroep naar de Hub
            return Outcome(
                "capability_unavailable",
                c.name,
                "Niet beschikbaar: opnieuw zoeken via MediaGuard is nog niet beschikbaar; er is niets voorgesteld.",
                reason_code="capability_unavailable",
                context=ctx,
            )
        elif target is None:
            return Outcome(
                "unknown",
                c.name,
                "Welke app bedoel je? Noem de naam; er is niets voorgesteld.",
                reason_code="doel_ontbreekt",
            )
        else:
            out = _propose(c, call, p, c.name, intent_id, {"app_id": target}, ACTION_IDS[c.verb or "stop"])
    else:
        out = _answer_read(c, call)
    out.context = ctx
    return out


def record(session: Session, vs: VoiceSession, t: Transcript, out: Outcome, intent_id: uuid.UUID) -> Intent:
    """Leg de uitkomst vast. ``decision`` komt alleen uit ``INTENT_DECISIONS``; 'uitgevoerd' bestaat niet."""
    row = Intent(
        id=intent_id,
        session_id=vs.id,
        transcript_id=t.id,
        intent_name=out.intent_name,
        confidence=t.stt_confidence,
        decision=out.decision,
        policy_reason_code=out.reason_code,
        proposal_ref=out.proposal_ref,
        citations=out.citations,
    )
    session.add(row)
    session.flush()
    return row
