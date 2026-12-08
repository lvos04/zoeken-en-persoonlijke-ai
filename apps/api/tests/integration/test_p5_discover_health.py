"""S-P5-24: discover, connector-gezondheid en statuspagina tonen de P5-functies eerlijk (B07-002/003/005, B15-001).

- niet gebouwd door een open besluit (``search.semantic``, ``ai.external``) blijft ``capability_unavailable``;
- een mislukte of te oude laatste indexrun is nooit ``healthy`` (V-051) en het totaal nooit "gezond";
- een model-app die uit staat is geen check; een ingestelde maar onbereikbare is ``degraded`` met ``engine_unavailable``.
"""

from __future__ import annotations

import re
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest

from search_ai.search.models import IndexRun, IndexSource
from search_ai.timeutil import utcnow
from search_ai.worker import Worker
from tests.conftest import FakeHub, pair

pytestmark = pytest.mark.integration

TYPEN = "Typen in de Hub blijft altijd mogelijk"


@contextmanager
def luisteraar() -> Iterator[str]:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    try:
        yield f"127.0.0.1:{s.getsockname()[1]}"
    finally:
        s.close()


def dichte_poort() -> str:
    with luisteraar() as adres:
        return adres


@pytest.fixture
def maak(app_factory: Callable[..., Any], fake_hub: FakeHub) -> Callable[..., Any]:
    def _m(**cfg: Any) -> Any:
        c = app_factory(**cfg)
        pair(c, fake_hub)
        Worker(c.app.state.settings).heartbeat(0)
        return c

    return _m


def run(c: Any, status: str, leeftijd: timedelta = timedelta(0), kind: str = "ingest") -> None:
    import uuid

    t = utcnow() - leeftijd
    with c.app.state.db.sessions() as s:
        s.add(
            IndexRun(
                kind=kind,
                status=status,
                started_at=t,
                finished_at=t,
                triggered_by="test",
                trace_id=uuid.uuid4(),
                error_code="boem" if status == "failed" else None,
            )
        )
        s.commit()


def health(c: Any, svc: Callable[..., Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    h = c.get("/connector/v1/health", headers=svc()).json()
    return h, {x["name"]: x for x in h["checks"]}


def totaal(c: Any) -> str:
    m = re.search(r'<p class="totaal">(.*?)</p>', c.get("/").text, flags=re.S)
    assert m
    return m.group(1)


@pytest.fixture
def svc(fake_hub: FakeHub) -> Callable[..., Any]:
    return fake_hub.service


def test_discover_niet_gebouwd_blijft_capability_unavailable_met_besluit(maak: Any, svc: Any) -> None:
    f = maak().get("/connector/v1/discover", headers=svc()).json()["functions"]
    assert f["search.semantic"].startswith("capability_unavailable") and "BG-06" in f["search.semantic"]
    assert f["ai.external"].startswith("capability_unavailable")
    assert not f["search.ingest"].startswith("capability_unavailable") and "ontbreekt" not in "".join(f.values())
    assert "geen taalmodel-app ingesteld" in f["search.qa_citations"]  # eerlijk: het antwoord staat uit, en waarom
    assert "uit (geen tts-app ingesteld)" in f["voice"] and "stt: capability_unavailable (besluit BG-06)" in f["voice"]


def test_laatste_indexrun_mislukt_is_niet_gezond(maak: Any, svc: Any) -> None:
    c = maak()
    run(c, "failed")
    h, checks = health(c, svc)
    assert checks["indexering"]["status"] == "degraded" and checks["indexering"]["reason_code"] == "laatste_run_mislukt"
    assert checks["indexering"]["observed_at"] and h["status"] != "healthy"
    assert "pil-gezond" not in totaal(c) and "Indexeren (laatste run)" in c.get("/").text


def test_verouderde_indexrun_is_onbekend_nooit_groen(maak: Any, svc: Any) -> None:
    c = maak()
    run(c, "succeeded", timedelta(days=3))
    h, checks = health(c, svc)
    assert checks["indexering"]["status"] == "unknown" and checks["indexering"]["reason_code"] == "meting_verouderd"
    assert h["status"] == "unknown"
    page = c.get("/").text
    assert "pil-gezond" not in totaal(c) and "meting_verouderd" in page and "Verouderd" in page


def test_ingestelde_onbereikbare_model_app_is_degraded_engine_unavailable(maak: Any, svc: Any) -> None:
    c = maak(local_llm_url="http://" + dichte_poort(), allow_loopback_hub=True, tts_address=dichte_poort())
    h, checks = health(c, svc)
    for naam in ("taalmodel", "spraak_tts"):
        assert (checks[naam]["status"], checks[naam]["reason_code"]) == ("degraded", "engine_unavailable")
    assert h["status"] == "degraded" and "pil-gezond" not in totaal(c)
    assert TYPEN in c.get("/").text.split("Spraak en persoonlijke AI")[1].split("Spraak herkennen")[0]


@pytest.mark.parametrize("ip", ["1.1.1.1", "100.64.0.10"])
def test_verboden_opgelost_adres_geeft_geen_verbinding_en_nooit_gezond(
    maak: Any, svc: Any, monkeypatch: pytest.MonkeyPatch, ip: str
) -> None:
    c = maak(local_llm_url="http://llm-app:11434", allow_loopback_hub=True, tts_address="tts-app:10200")
    verbonden: list[Any] = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [(2, 1, 6, "", (ip, port))])
    monkeypatch.setattr(socket.socket, "connect", lambda self, addr: verbonden.append(addr))
    _, checks = health(c, svc)
    assert verbonden == []
    for naam in ("taalmodel", "spraak_tts"):
        assert (checks[naam]["status"], checks[naam]["reason_code"]) == ("degraded", "engine_unavailable")


def test_actieve_bron_zonder_indexrun_is_niet_gezond_en_zegt_dat(maak: Any, svc: Any) -> None:
    c = maak()
    zonder = c.get("/").text
    assert "voeg een bron toe en geef toestemming" in zonder
    with c.app.state.db.sessions() as sess:
        sess.add(IndexSource(kind="files", name="Test", owner_sub="u", status="active", created_by="u", updated_by="u"))
        sess.commit()
    page = c.get("/").text
    assert "Nog geen indexrun afgerond" in page and "voeg een bron toe" not in page and "pil-gezond" not in totaal(c)


def test_model_app_die_uit_staat_is_geen_check_en_maakt_totaal_niet_slechter(maak: Any, svc: Any) -> None:
    c = maak()
    h, checks = health(c, svc)
    assert "taalmodel" not in checks and "spraak_tts" not in checks and "indexering" not in checks
    assert h["status"] == "healthy"
    page = c.get("/").text
    assert "pil-gezond" in totaal(c) and "Niet ingesteld" in page  # zichtbaar als open instelling, zonder te tellen


def test_gezonde_ingest_en_bereikbare_model_apps_kloppen_overal(maak: Any, svc: Any) -> None:
    with luisteraar() as llm, luisteraar() as spraak:
        c = maak(local_llm_url="http://" + llm, allow_loopback_hub=True, tts_address=spraak)
        run(c, "succeeded")
        h, checks = health(c, svc)
        assert h["status"] == "healthy"
        assert all(checks[n]["status"] == "healthy" for n in ("indexering", "taalmodel", "spraak_tts"))
        assert "max_age_s" in checks["indexering"]["detail"]
        d = c.get("/connector/v1/discover", headers=svc()).json()
        assert "indexering" in d["limits"]["max_age_s"]
        assert d["functions"]["search.qa_citations"].endswith("lokale taalmodel-app)")
        assert d["functions"]["voice"].startswith("getypte sessies") and "tts: beschikbaar" in d["functions"]["voice"]
        page = c.get("/").text
        assert TYPEN in page and "pil-gezond" in totaal(c)
        assert "Semantisch zoeken" in page and "BG-06" in page and "Nog niet beschikbaar" in page
