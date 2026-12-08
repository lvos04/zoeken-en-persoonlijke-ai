"""B15-004 — uitspraak van een tekst via de optionele ``tts``-app (Wyoming over TCP), getest met een simulator
(``tests/e2e/sim_tts.py``). Audio wordt nooit bewaard; zonder ``tts`` blijft de tekst gewoon beschikbaar."""

from __future__ import annotations

import importlib.util
import io
import time
import uuid
import wave
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import func, select

from search_ai.config import Settings
from search_ai.models import IdempotencyRecord
from search_ai.voice import tts
from search_ai.voice.models import TtsJob
from tests.conftest import REPO_ROOT, idem, pair
from tests.integration.test_b15_sessions import V, db, start, turn

pytestmark = pytest.mark.integration

_spec = importlib.util.spec_from_file_location("sim_tts", REPO_ROOT / "tests" / "e2e" / "sim_tts.py")
sim_tts = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(sim_tts)  # type: ignore[union-attr]

Auth = Callable[..., dict[str, str]]


@pytest.fixture
def sim() -> Iterator[Callable[..., Any]]:
    made: list[Any] = []

    def _make(mode: str = "normaal") -> Any:
        s = sim_tts.TtsSim(mode)
        made.append(s)
        return s

    yield _make
    for s in made:
        s.close()


def speak(c: Any, auth: Auth, sid: str, tid: str, sub: str = "user-a", role: str = "viewer") -> Any:
    return c.post(f"{V}/sessions/{sid}/transcripts/{tid}/speech", headers=idem(auth(role, sub=sub)))


@pytest.fixture
def make(app_factory: Callable[..., Any], fake_hub: Any, auth: Auth) -> Callable[..., tuple[Any, str, str]]:
    def _m(**cfg: Any) -> tuple[Any, str, str]:
        c = app_factory(**cfg)
        pair(c, fake_hub)
        s = start(c, auth)
        t = turn(c, auth, s["id"]).json()
        return c, s["id"], t["id"]

    return _m


def caps(c: Any, auth: Auth) -> str:
    return str(c.get(f"{V}/status", headers=auth("viewer")).json()["capabilities"]["tts"])


def test_zonder_tts_501_en_tekst_blijft(make: Any, auth: Auth) -> None:
    c, sid, tid = make()
    r = speak(c, auth, sid, tid)
    assert r.status_code == 501 and r.json()["code"] == "capability_unavailable"
    assert caps(c, auth) == "capability_unavailable"
    items = c.get(f"{V}/sessions/{sid}/transcripts", headers=auth("viewer", sub="user-a")).json()["items"]
    assert items[0]["text"]
    with db(c) as ses:
        assert ses.scalar(select(func.count()).select_from(TtsJob)) == 0


def test_simulator_levert_wav(make: Any, auth: Auth, sim: Any, data_dir: Any) -> None:
    s = sim()
    c, sid, tid = make(tts_address=s.address, tts_voice="nl_test")
    assert caps(c, auth) == "available"
    with db(c) as ses:
        voor = ses.scalar(select(func.count()).select_from(IdempotencyRecord))
    r = speak(c, auth, sid, tid)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(r.content)) as w:
        assert w.getframerate() == 22050 and w.getnframes() == 1500
    assert s.requests[0]["type"] == "synthesize" and s.requests[0]["data"]["voice"] == {"name": "nl_test"}
    with db(c) as ses:
        assert [j.status for j in ses.scalars(select(TtsJob))] == ["done"]
        assert ses.scalar(select(func.count()).select_from(IdempotencyRecord)) == voor  # geen audio in idempotency
    assert not [p for p in data_dir.rglob("*") if p.suffix in (".wav", ".pcm", ".mp3")]


@pytest.mark.parametrize("mode", ["storing", "corrupt", "fout", "te_groot", "timeout"])
def test_storing_503_en_job_failed(make: Any, auth: Auth, sim: Any, mode: str) -> None:
    c, sid, tid = make(tts_address=sim(mode).address, http_read_timeout_s=0.5)
    r = speak(c, auth, sid, tid)
    assert r.status_code == 503 and r.json()["code"] == "engine_unavailable" and "Retry-After" in r.headers
    with db(c) as ses:
        assert [j.status for j in ses.scalars(select(TtsJob))] == ["failed"]


def test_druppelende_server_valt_binnen_totaalplafond(
    make: Any, auth: Auth, sim: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tts, "MAX_TOTAL_S", 1.0)
    c, sid, tid = make(tts_address=sim("druppel").address, http_read_timeout_s=5.0)
    t0 = time.monotonic()
    r = speak(c, auth, sid, tid)
    assert time.monotonic() - t0 < 3.0
    assert r.status_code == 503 and r.json()["code"] == "engine_unavailable"
    with db(c) as ses:
        assert [j.status for j in ses.scalars(select(TtsJob))] == ["failed"]


def test_beeindigde_sessie_410_eigenaar_404_ander(make: Any, auth: Auth, sim: Any) -> None:
    c, sid, tid = make(tts_address=sim().address)
    assert c.post(f"{V}/sessions/{sid}/end", headers=idem(auth("viewer", sub="user-a"))).status_code == 200
    assert speak(c, auth, sid, tid).status_code == 410
    assert speak(c, auth, sid, tid, sub="user-b").status_code == 404
    with db(c) as ses:
        assert ses.scalar(select(func.count()).select_from(TtsJob)) == 0


def test_onverwachte_fout_zet_job_op_failed(make: Any, auth: Auth, sim: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def boem(*a: Any, **k: Any) -> bytes:
        raise RuntimeError("onverwacht")

    monkeypatch.setattr(tts, "synthesize", boem)
    c, sid, tid = make(tts_address=sim().address)
    try:
        r = speak(c, auth, sid, tid)
        assert r.status_code == 500
    except RuntimeError:
        pass
    with db(c) as ses:
        assert [(j.status, j.error_code) for j in ses.scalars(select(TtsJob))] == [("failed", "intern")]


def test_onbereikbaar_503(make: Any, auth: Auth, sim: Any) -> None:
    s = sim()
    s.close()
    c, sid, tid = make(tts_address=s.address)
    assert speak(c, auth, sid, tid).status_code == 503


def test_andere_gebruiker_en_beheerder_404(make: Any, auth: Auth, sim: Any) -> None:
    c, sid, tid = make(tts_address=sim().address)
    assert speak(c, auth, sid, tid, sub="user-b").status_code == 404
    assert speak(c, auth, sid, tid, sub="admin-1", role="admin").status_code == 404
    assert speak(c, auth, sid, str(uuid.uuid4())).status_code == 404
    with db(c) as ses:
        assert ses.scalar(select(func.count()).select_from(TtsJob)) == 0


@pytest.mark.parametrize(
    "adres",
    [
        "100.64.0.1:10200",
        "8.8.8.8:10200",
        "169.254.1.1:10200",
        "[fe80::1]:10200",
        "[2001:db8::1]:10200",
        "127.1:10200",
        "2130706433:10200",
        "http://10.0.0.1:10200",
        "10.0.0.1",
        "10.0.0.1:0",
    ],
)
def test_verboden_adressen_geweigerd(adres: str) -> None:
    assert tts.parse_address(adres) is None


@pytest.mark.parametrize(
    "adres",
    ["127.0.0.1:10200", "10.1.2.3:10200", "172.16.0.5:1", "192.168.1.9:10200", "[fd00::5]:10200", "tts.lan:10200"],
)
def test_toegestane_adressen(adres: str) -> None:
    assert tts.parse_address(adres) is not None


def test_dns_naar_verboden_adres_geweigerd(data_dir: Any) -> None:
    def resolver(host: str, port: int, **kw: Any) -> list[Any]:
        return [(2, 1, 6, "", ("100.64.0.1", port))]

    s = Settings(data_dir=data_dir, tts_address="tts.lan:10200")
    with pytest.raises(tts.TtsError) as e:
        tts.synthesize(s, "hoi", resolver)
    assert e.value.code == "adres_niet_toegestaan"


def test_ongeldig_adres_is_niet_ingesteld(make: Any, auth: Auth) -> None:
    c, sid, tid = make(tts_address="100.64.0.1:10200")
    assert caps(c, auth) == "capability_unavailable"
    assert speak(c, auth, sid, tid).status_code == 501
