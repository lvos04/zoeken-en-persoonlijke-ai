"""API-contracttests van de vertaalapp ``mt`` (B03 §F3.5.4, contract §5; S-P5-103, JLT-27 deel mt).

Alles over een echte socket tegen de echte dienst met een deterministische motor (geen model, geen netwerk)."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import socket
import stat
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any

import pytest
from mt_app import engine as mt_engine
from mt_app import server as mt_server
from mt_app.engine import EngineError, verify_artifact
from mt_app.server import MAX_BODY, State, load_or_create_secret, prepare

from .conftest import FakeEngine, Mt, make_artifact, start


def batch(n: int = 2, **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model_id": "opus-mt-en-nl",
        "source_lang": "en",
        "target_lang": "nl",
        "segments": [
            {"id": f"s{i}", "text": f"Hello {i}.", "context_before": None, "context_after": None} for i in range(n)
        ],
        "options": {"beam_size": 4, "max_length": 256},
    }
    body.update(over)
    return body


def test_healthz_en_readyz_zonder_auth(mt: Mt) -> None:
    assert mt.request("GET", "/healthz", token=None)[:2] == (200, {"status": "ok"})
    status, body, _ = mt.request("GET", "/readyz", token=None)
    assert status == 200 and body["status"] == "ready"
    assert body["artifact_sha256"] == json.loads(mt.model_json.read_text())["artefact"]["sha256"]


def test_batch_vertaalt_alle_segmenten_in_volgorde(mt: Mt) -> None:
    status, body, _ = mt.request("POST", "/translate/v1/batch", batch(3))
    assert status == 200
    assert [s["id"] for s in body["segments"]] == ["s0", "s1", "s2"]
    assert [s["text"] for s in body["segments"]] == ["nl:Hello 0.", "nl:Hello 1.", "nl:Hello 2."]
    assert body["model_id"] == "opus-mt-en-nl" and body["revision"] == "8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31"
    assert isinstance(body["elapsed_ms"], int)
    assert mt.engine is not None and mt.engine.calls[-1][1:] == (4, 256)


def test_models_noemt_de_sha256_uit_model_json(mt: Mt) -> None:
    status, body, _ = mt.request("GET", "/translate/v1/models")
    model = json.loads(mt.model_json.read_text())
    assert status == 200
    assert body == {
        "models": [
            {
                "id": "opus-mt-en-nl",
                "pair": "en-nl",
                "revision": model["bron"]["revisie"],
                "artifact_sha256": model["artefact"]["sha256"],
                "license": "CC-BY-4.0",
                "quantization": "int8",
                "threads": 2,
            }
        ]
    }


@pytest.mark.parametrize("path", ["/translate/v1/batch", "/translate/v1/models"])
@pytest.mark.parametrize(("token", "reason"), [(None, "geen_token"), ("fout-" + "x" * 60, "ongeldig_token")])
def test_zonder_of_met_fout_geheim_401(mt: Mt, path: str, token: str | None, reason: str) -> None:
    method = "POST" if path.endswith("batch") else "GET"
    status, body, headers = mt.request(method, path, batch() if method == "POST" else None, token=token)
    assert status == 401 and body["code"] == "unauthorized" and body["details"]["reason"] == reason
    assert headers["WWW-Authenticate"] == "Bearer" and body["trace_id"]
    assert mt.engine is not None and mt.engine.calls == [(["The weather is nice today."], 4, 256)]  # alleen de zelftest


def test_ander_schema_dan_bearer_401(mt: Mt) -> None:
    status, body, _ = mt.request(
        "GET", "/translate/v1/models", token=None, headers={"Authorization": f"Basic {mt.secret}"}
    )
    assert status == 401 and body["details"]["reason"] == "geen_token"


def test_geheim_wordt_constant_time_op_vaste_lengte_vergeleken(mt: Mt, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[int, int]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        seen.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(mt_server.hmac, "compare_digest", spy)
    for token in ("kort", mt.secret, mt.secret + "x" * 500):
        mt.request("GET", "/translate/v1/models", token=token)
    assert seen == [(32, 32)] * 3  # sha256 van beide kanten: geen lengteorakel
    assert mt.state.secret_digest == hashlib.sha256(mt.secret.encode()).digest()


def _too_large_request(path: str, auth: bool, secret: str) -> bytes:
    head = f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {MAX_BODY + 1}\r\n"
    if auth:
        head += f"Authorization: Bearer {secret}\r\n"
    return head.encode() + b"\r\n" + b"a" * (MAX_BODY + 1)


@pytest.mark.parametrize("path", ["/translate/v1/batch", "/bestaat-niet", "/healthz"])
@pytest.mark.parametrize("auth", [False, True])
def test_te_groot_413_voor_routering_en_auth_over_een_echte_socket(mt: Mt, path: str, auth: bool) -> None:
    """V-039/V-040: > 1 MiB zonder geheim geeft 413 (niet 401), op elke route, en het antwoord komt echt aan."""
    answer = mt.raw(_too_large_request(path, auth, mt.secret))
    assert answer.startswith(b"HTTP/1.1 413 "), answer[:80]
    body = json.loads(answer.split(b"\r\n\r\n", 1)[1])
    assert body["code"] == "payload_too_large" and body["details"] == {"max_bytes": MAX_BODY}
    assert mt.engine is not None and len(mt.engine.calls) == 1  # alleen de zelftest


def test_te_groot_chunked_zonder_content_length_413(mt: Mt) -> None:
    chunk = b"a" * 65536
    payload = b"POST /translate/v1/batch HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
    payload += (f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n") * 17 + b"0\r\n\r\n"
    answer = mt.raw(payload)
    assert answer.startswith(b"HTTP/1.1 413 "), answer[:80]


def _send_quietly(sock: socket.socket, data: bytes) -> None:
    with contextlib.suppress(OSError):
        sock.sendall(data)


@pytest.mark.parametrize("size_line", [b"-1", b"-0x1", b"-01", b"0x1", b"+1", b"1 1", b"123456789"])
def test_ongeldige_chunkgrootte_direct_400_zonder_de_body_te_lezen(mt: Mt, size_line: bytes) -> None:
    """B1: ``int(x, 16)`` accepteert ``-1``; ``read(-1)`` las dan vóór auth tot EOF. Nu: zonder geheim, met meer dan
    1 MiB erachter, direct 400 en de server sluit, terwijl de client zijn schrijfkant open houdt."""
    head = b"POST /translate/v1/batch HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
    data = b"a" * (2 * MAX_BODY)
    tracemalloc.start()
    begin = time.monotonic()
    try:
        with socket.create_connection(("127.0.0.1", mt.port), timeout=10) as s:
            s.sendall(head + size_line + b"\r\n")
            sender = threading.Thread(target=_send_quietly, args=(s, data), daemon=True)
            sender.start()
            chunks = []
            while True:  # nooit shutdown(SHUT_WR): sluit de server niet zelf, dan volgt TimeoutError
                try:
                    chunk = s.recv(65536)
                except ConnectionResetError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            sender.join(10)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    answer = b"".join(chunks)
    assert answer.startswith(b"HTTP/1.1 400 "), answer[:80]
    assert json.loads(answer.split(b"\r\n\r\n", 1)[1])["message"] == "Ongeldige chunked body."
    assert time.monotonic() - begin < 5
    assert peak < MAX_BODY, peak  # de body is niet in het geheugen gelezen
    assert mt.engine is not None and len(mt.engine.calls) == 1


def test_chunked_binnen_de_grens_werkt(mt: Mt) -> None:
    data = json.dumps(batch(1)).encode()
    payload = (
        f"POST /translate/v1/batch HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {mt.secret}\r\n"
        "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
    ).encode()
    payload += f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n"
    answer = mt.raw(payload)
    assert answer.startswith(b"HTTP/1.1 200 "), answer[:80]


def test_expect_100_continue_met_te_grote_lengte_krijgt_413_zonder_body(mt: Mt) -> None:
    payload = f"POST /translate/v1/batch HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\nContent-Length: {MAX_BODY + 1}\r\n\r\n"
    answer = mt.raw(payload.encode())
    assert answer.startswith(b"HTTP/1.1 413 ") and b"100 Continue" not in answer


def test_precies_1_mib_is_niet_te_groot(mt: Mt) -> None:
    body = json.dumps(batch(1)).encode()
    body += b" " * (MAX_BODY - len(body))
    assert mt.request("POST", "/translate/v1/batch", body)[0] == 200


def test_512_segmenten_mag_513_niet(mt: Mt) -> None:
    assert mt.request("POST", "/translate/v1/batch", batch(512))[0] == 200
    status, body, _ = mt.request("POST", "/translate/v1/batch", batch(513))
    assert status == 422 and body["code"] == "validation_error"
    assert {"veld": "segments", "fout": "meer dan 512 segmenten"} in body["details"]["fouten"]


@pytest.mark.parametrize(
    ("change", "veld"),
    [
        ({"segments": [{"id": "a", "text": "x" * 1001}]}, "segments[0].text"),
        ({"segments": [{"id": "a", "text": ""}]}, "segments[0].text"),
        ({"segments": [{"id": "a", "text": "ok", "context_before": "x" * 1001}]}, "segments[0].context_before"),
        ({"segments": [{"id": "a", "text": "ok"}, {"id": "a", "text": "ok"}]}, "segments[1].id"),
        ({"segments": [{"id": "a" * 129, "text": "ok"}]}, "segments[0].id"),
        ({"segments": [{"id": "a", "text": "ok", "extra": 1}]}, "segments[0].extra"),
        ({"segments": []}, "segments"),
        ({"extra": True}, "extra"),
        ({"model_id": "ander-model"}, "model_id"),
        ({"options": {"beam_size": 9}}, "options.beam_size"),
        ({"options": {"beam_size": True}}, "options.beam_size"),
        ({"options": {"max_length": 513}}, "options.max_length"),
        ({"options": {"temperatuur": 1}}, "options.temperatuur"),
    ],
)
def test_ongeldige_invoer_422_als_geheel_nooit_afgekapt(mt: Mt, change: dict[str, Any], veld: str) -> None:
    status, body, _ = mt.request("POST", "/translate/v1/batch", batch(1, **change))
    assert status == 422 and body["code"] == "validation_error"
    assert veld in {f["veld"] for f in body["details"]["fouten"]}
    assert mt.engine is not None and len(mt.engine.calls) == 1


def test_geen_json_422(mt: Mt) -> None:
    status, body, _ = mt.request("POST", "/translate/v1/batch", b"{kapot")
    assert status == 422 and body["code"] == "validation_error"


def test_diep_geneste_json_422_geen_recursionerror(mt: Mt, capsys: pytest.CaptureFixture[str]) -> None:
    """B2: 200 000 keer ``[`` (binnen 1 MiB) gaf RecursionError, geen antwoord en een traceback."""
    status, body, _ = mt.request("POST", "/translate/v1/batch", b"[" * 200_000)
    assert status == 422 and body["details"]["fouten"] == [{"veld": "", "fout": "geen JSON"}]
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("line", "status"),
    [
        (b"GET / HTTP/9.9", b"505"),
        (b"GET /x?secret=1 extra HTTP/1.1", b"400"),
        (b"GET /x?secret=1" + b"a" * 70_000 + b" HTTP/1.1", b"414"),
    ],
)
def test_misvormde_verzoekregel_krijgt_antwoord_zonder_traceback_of_query_in_de_log(
    mt: Mt, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str], line: bytes, status: bytes
) -> None:
    """B3/K1: ``path`` en ``command`` ontbreken dan; log_request gaf AttributeError en de client kreeg niets."""
    with caplog.at_level(logging.INFO, logger="mt"):
        answer = mt.raw(line + b"\r\nHost: x\r\n\r\n")
    assert status in answer[:2000], answer[:200]  # bij HTTP/9.9 stuurt de basisklasse alleen de foutpagina
    err = capsys.readouterr().err
    assert "AttributeError" not in err and "Traceback" not in err
    assert f"http: code {status.decode()}" in caplog.text
    assert "secret" not in caplog.text and "extra" not in caplog.text and "9.9" not in caplog.text


@pytest.mark.parametrize(("src", "tgt"), [("de", "nl"), ("nl", "en"), ("en", "fr")])
def test_onbekend_taalpaar_422_language_pair_unsupported(mt: Mt, src: str, tgt: str) -> None:
    status, body, _ = mt.request("POST", "/translate/v1/batch", batch(1, source_lang=src, target_lang=tgt))
    assert status == 422 and body["code"] == "language_pair_unsupported"
    assert body["details"] == {"supported": ["en-nl"]}


def test_onbekende_route_en_methode_404(mt: Mt) -> None:
    assert mt.request("GET", "/translate/v1/batch")[1]["code"] == "not_found"
    assert mt.request("DELETE", "/translate/v1/models")[0] == 404
    assert mt.request("GET", "/v1/translate")[0] == 404


def test_tweede_gelijktijdige_batch_503_busy_met_retry_after(mt: Mt) -> None:
    assert mt.engine is not None
    mt.engine.gate = threading.Event()
    first: list[int] = []
    t = threading.Thread(target=lambda: first.append(mt.request("POST", "/translate/v1/batch", batch(1))[0]))
    t.start()
    for _ in range(100):
        if len(mt.engine.calls) == 2:
            break
        threading.Event().wait(0.02)
    status, body, headers = mt.request("POST", "/translate/v1/batch", batch(1))
    mt.engine.gate.set()
    t.join(5)
    assert status == 503 and body["code"] == "busy" and headers["Retry-After"] == "2"
    assert first == [200]


def test_motorfout_503_engine_unavailable_zonder_tekst_in_de_log(mt: Mt, caplog: pytest.LogCaptureFixture) -> None:
    assert mt.engine is not None

    def boom(texts: list[str], beam_size: int, max_length: int) -> list[str]:
        raise RuntimeError("geheime-zin " + texts[0])

    mt.engine.translate = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="mt"):
        status, body, headers = mt.request(
            "POST", "/translate/v1/batch", batch(1, segments=[{"id": "a", "text": "Privézin 42"}])
        )
    assert status == 503 and body["code"] == "engine_unavailable" and headers["Retry-After"] == "30"
    assert "Privézin" not in caplog.text and "geheime-zin" not in caplog.text and "RuntimeError" in caplog.text


def test_geen_tekst_en_geen_geheim_in_de_logs(mt: Mt, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="mt"):
        mt.request(
            "POST", "/translate/v1/batch", batch(1, segments=[{"id": "a", "text": "Mijn adres is Dorpsstraat 1"}])
        )
        mt.request("POST", "/translate/v1/batch?tekst=lek", batch(1), token="fout-" + "y" * 40)
        mt.raw(_too_large_request("/translate/v1/batch", True, mt.secret))
    assert "POST /translate/v1/batch 200" in caplog.text
    for verboden in ("Dorpsstraat", mt.secret, "fout-yyyy", "lek", "Bearer"):
        assert verboden not in caplog.text, verboden


def _broken(tmp_path: Path, how: str) -> tuple[Path, Path]:
    model_json, model_dir = make_artifact(tmp_path)
    target = model_dir / "model.bin"
    if how == "byte":
        data = bytearray(target.read_bytes())
        data[len(data) // 2] ^= 0x01
        target.write_bytes(bytes(data))
    elif how == "ontbreekt":
        target.unlink()
    elif how == "map_weg":
        for p in model_dir.iterdir():
            p.unlink()
        model_dir.rmdir()
    elif how == "extra":
        (model_dir / "extra.bin").write_bytes(b"x")
    elif how == "model_json_weg":
        model_json.unlink()
    return model_json, model_dir


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        ("byte", "model_sha256_afwijkend"),
        ("ontbreekt", "model_ontbreekt"),
        ("map_weg", "model_ontbreekt"),
        ("extra", "model_ontbreekt"),
        ("model_json_weg", "modelbeschrijving_ongeldig"),
    ],
)
def test_ontbrekend_of_corrupt_model_readyz_503_en_geen_vertaling(tmp_path: Path, how: str, reason: str) -> None:
    model_json, model_dir = _broken(tmp_path, how)
    for mt in start(tmp_path, model_json, model_dir):
        status, body, _ = mt.request("GET", "/readyz", token=None)
        assert status == 503 and body == {"status": "not_ready", "reason": reason}
        assert mt.request("GET", "/healthz", token=None)[0] == 200
        for method, path in (("POST", "/translate/v1/batch"), ("GET", "/translate/v1/models")):
            status, body, headers = mt.request(method, path, batch(1) if method == "POST" else None)
            assert status == 503 and body["code"] == "engine_unavailable" and body["details"]["reason"] == reason
            assert headers["Retry-After"] == "30"
        assert mt.engine is None  # de motor is nooit geladen: geen vertaling


class _EchoEngine:
    def __init__(self, model_dir: Path, threads: int) -> None:
        pass

    def translate(self, texts: list[str], beam_size: int, max_length: int) -> list[str]:
        return list(texts)


def test_onleesbaar_model_geeft_een_reden_en_blijft_niet_hangen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """K3: een PermissionError bij het lezen stopte prepare() stil op ``bezig_met_laden``."""
    model_json, model_dir = make_artifact(tmp_path)

    def geweigerd(path: Path) -> str:
        raise PermissionError(13, "geweigerd")

    monkeypatch.setattr(mt_engine, "sha256_file", geweigerd)
    with pytest.raises(EngineError) as exc:
        verify_artifact(model_json, model_dir)
    assert exc.value.code == "model_onleesbaar"
    for mt in start(tmp_path, model_json, model_dir):
        assert mt.request("GET", "/readyz", token=None)[1] == {"status": "not_ready", "reason": "model_onleesbaar"}


def test_model_staat_klaar_voordat_de_motor_ready_maakt(tmp_path: Path) -> None:
    """K2: ``ready`` hangt aan ``engine``; ``model`` moet er dan al zijn (anders KeyError in /readyz)."""
    order: list[str] = []

    class Volgorde(State):
        def __setattr__(self, name: str, value: Any) -> None:
            if name in ("engine", "model") and value:
                order.append(name)
            super().__setattr__(name, value)

    model_json, model_dir = make_artifact(tmp_path)
    state = Volgorde(threads=1)
    secret_file = tmp_path / "appdata" / "secrets" / "mt_api_key"
    prepare(state, secret_file, model_json, model_dir, FakeEngine, threading.Event(), 0.01)
    assert state.ready and order == ["model", "engine"]


def test_zelftest_die_niet_vertaalt_houdt_de_dienst_niet_ready(tmp_path: Path) -> None:
    model_json, model_dir = make_artifact(tmp_path)
    for mt in start(tmp_path, model_json, model_dir, _EchoEngine):
        assert mt.request("GET", "/readyz", token=None)[1] == {"status": "not_ready", "reason": "zelftest_mislukt"}


# ---------------------------------------------------------------------- geheim in de eigen geheimenmap


def test_geheim_eenmalig_aangemaakt_0600_in_0700_en_nooit_overschreven(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "mt_api_key"
    first = load_or_create_secret(path)
    assert len(first) >= 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert load_or_create_secret(path) == first


def test_geheim_via_symlink_geweigerd(tmp_path: Path) -> None:
    real = tmp_path / "elders"
    real.write_text("x" * 64)
    path = tmp_path / "secrets" / "mt_api_key"
    path.parent.mkdir()
    path.symlink_to(real)
    with pytest.raises(OSError):
        load_or_create_secret(path)


def test_geheim_met_groepsrechten_zonder_acl_geweigerd(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "mt_api_key"
    load_or_create_secret(path)
    os.chmod(path, 0o640)
    with pytest.raises(mt_server.SecretError, match="verwacht 600"):
        load_or_create_secret(path)


def test_geheim_te_kort_geweigerd(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "mt_api_key"
    path.parent.mkdir()
    path.write_text("kort")
    os.chmod(path, 0o600)
    with pytest.raises(mt_server.SecretError, match="te kort"):
        load_or_create_secret(path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root mag overal schrijven; de CI draait deze test als nobody")
def test_onbruikbare_geheimenmap_wacht_en_herstelt_zonder_herstart(tmp_path: Path) -> None:
    """ACL-beleid: niet crashen; niet-ready met reden, elke ronde opnieuw proberen en zelf doorgaan zodra het klopt."""
    model_json, model_dir = make_artifact(tmp_path)
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    os.chmod(appdata, 0o500)
    for mt in start(tmp_path, model_json, model_dir):
        assert mt.request("GET", "/readyz", token=None)[1] == {"status": "not_ready", "reason": "geheim_onbruikbaar"}
        assert mt.request("POST", "/translate/v1/batch", batch(1))[1]["code"] == "engine_unavailable"
        os.chmod(appdata, 0o700)
        for _ in range(100):
            if mt.state.ready:
                break
            threading.Event().wait(0.05)
        assert mt.request("GET", "/readyz", token=None)[0] == 200
