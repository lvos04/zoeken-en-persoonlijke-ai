"""Image, manifest, installatiedoc en OpenAPI van de vertaalapp ``mt`` (S-P5-103, contract 1.4 §1.1/§9/§10, E-003).

De image zelf (bouwen, starten zonder uitgaand verkeer, rechten per proces, gewijzigd artefact) controleert
``deploy/mt/smoke-test.sh`` in de CI-job ``mt-image``."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from mt_app import __main__ as mt_main
from mt_app.server import ROUTES

from .conftest import REPO_ROOT

DOCKERFILE = (REPO_ROOT / "deploy" / "mt" / "Dockerfile").read_text(encoding="utf-8")
MANIFEST_PATH = REPO_ROOT / "deploy" / "manifest" / "mt.manifest.yaml"
MANIFEST: dict[str, Any] = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
# contract 1.4 §1.1, rij mt: de vaste basisimage van mt (een andere digest dan die van de alles-in-één image)
BASE_DIGEST = "sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64"
VERBODEN = re.compile(r"^(torch|transformers|tokenizers|safetensors|huggingface[-_]hub|accelerate)\b", re.I)


def test_runtime_vereisten_zonder_torch_of_transformers_en_exact_gepind() -> None:
    lines = [
        r
        for r in (REPO_ROOT / "apps" / "mt" / "requirements.lock").read_text().splitlines()
        if r and not r.startswith("#")
    ]
    assert {r.split("==")[0] for r in lines} == {"ctranslate2", "sentencepiece", "numpy", "PyYAML"}
    assert all(re.fullmatch(r"[\w.-]+==[\w.+-]+", r) for r in lines), lines
    assert not [r for r in lines if VERBODEN.match(r)]


def test_dockerfile_vaste_basis_geen_omzettools_in_de_runtime() -> None:
    assert f"python:3.12.16-slim-bookworm@{BASE_DIGEST}" in DOCKERFILE
    stages = DOCKERFILE.split("\nFROM ")
    runtime = stages[-1]
    assert runtime.startswith("${PYTHON_IMAGE}\n")  # laatste fase = runtime, zonder naam
    # alleen het artefact uit de omzetfase, nooit de site-packages of de werkmap
    assert re.findall(r"COPY --from=(\S+) (\S+)", runtime) == [("deps", "/install"), ("omzetten", "/model")]
    assert "converter-requirements" not in runtime and "pip install" not in runtime
    assert "find_spec(m) for m in ('torch', 'transformers')" in runtime  # bouwt niet als ze er toch in komen
    assert "verify_artifact" in runtime and "COPY apps/mt/MODEL.json apps/mt/NOTICE" in runtime


def test_dockerfile_poort_healthcheck_en_start_volgens_het_contract() -> None:
    assert "EXPOSE 30470\n" in DOCKERFILE and 'VOLUME ["/appdata"]' in DOCKERFILE
    assert 'CMD ["python", "/usr/local/lib/mt/healthcheck.py"]' in DOCKERFILE  # exec-vorm, /readyz
    assert "SEARCH_AI_PORT=30470" in DOCKERFILE  # de gedeelde healthcheck leest die poort
    assert DOCKERFILE.rstrip().endswith('CMD ["python", "-m", "mt_app"]')
    assert "USER " not in DOCKERFILE  # start als root alleen voor /appdata, daarna 568 (contract §2.2)
    for verboden in ("docker.sock", "HF_TOKEN", "--privileged", "cap_add", "ENTRYPOINT"):
        assert verboden not in DOCKERFILE, verboden


def test_manifest_model_app_standaard_uit_zonder_egress_en_zonder_gpu() -> None:
    m = MANIFEST
    assert m["app_id"] == "mt" and m["install"]["method"] == "custom_app"
    assert m["model_app"] == {"kind": "mt", "default_enabled": False, "allow_egress": False, "gpu_required": False}
    assert m["custom_app"]["gpu"] == "none" and m["privileges"] == {
        "privileged": False,
        "cap_add": [],
        "devices": [],
        "gpu": "none",
    }
    assert m["custom_app"]["env"] == [] and m["custom_app"]["run_as"] == {"mode": "image_default"}
    assert [(p["container_port"], p["host_port"]) for p in m["network"]["ports"]] == [(30470, {"param": "host_port"})]
    assert next(p for p in m["parameters"] if p["name"] == "host_port")["default"] == 30470
    assert m["network"]["host_network"] is False and m["healthcheck"]["monitor"]["pad"] == "/readyz"
    assert m["image"]["repository"] == "ghcr.io/lvos04/mt" and m["image"]["tag"] == m["version"] != "latest"
    # eerlijk: nog geen release, dus nog geen digest (zie test_manifest_strict_met_de_validator)
    assert m["image"]["digest"] is None or re.fullmatch(r"sha256:[0-9a-f]{64}", m["image"]["digest"])
    assert "HUB_" not in yaml.safe_dump(m)  # alleen het commentaar noemt HUB_*


def test_manifest_strict_met_de_validator() -> None:
    """Met een validator die ``model_app`` kent (appstore-en-fork na dec0f37) is het manifest geldig zodra de digest er
    is; zonder digest blijft precies ``model_app_digest_ontbreekt`` over. De gepinde validator van de CI kent
    ``model_app`` nog niet; die pin ophogen is een orchestratiestap (skill contractkopie-pins), dus dan een skip."""
    tool = os.environ.get("JL_MANIFEST", "")
    if not tool:
        pytest.skip("validator van appstore-en-fork niet beschikbaar (JL_MANIFEST niet gezet)")
    text = MANIFEST_PATH.read_text()
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / f"mt-manifest-{os.getpid()}.yaml"
    try:
        tmp.write_text(text.replace("  digest: null\n", '  digest: "sha256:' + "1" * 64 + '"\n'))
        met_digest = subprocess.run(
            [tool, "validate", "--strict", str(tmp)], capture_output=True, text=True, check=False
        )
    finally:
        tmp.unlink(missing_ok=True)
    if "Onbekend veld 'model_app'" in met_digest.stdout:
        pytest.skip(
            "gepinde validator kent model_app nog niet; pin ophogen is een orchestratiestap (S-P5-103 open punt)"
        )
    assert met_digest.returncode == 0 and "0 fout(en)" in met_digest.stdout, met_digest.stdout
    echt = subprocess.run(
        [tool, "validate", "--strict", str(MANIFEST_PATH)], capture_output=True, text=True, check=False
    )
    if MANIFEST["image"]["digest"] is None:
        fouten = [r for r in echt.stdout.splitlines() if r.strip().startswith("FOUT")]
        assert echt.returncode == 1 and len(fouten) == 1 and "model_app_digest_ontbreekt" in fouten[0], echt.stdout
    else:
        assert echt.returncode == 0, echt.stdout


def test_custom_app_uitleg_alleen_formulier_zonder_geheimen() -> None:
    doc = (REPO_ROOT / "deploy" / "mt" / "CUSTOM_APP.md").read_text(encoding="utf-8")
    for needle in ("Custom App", "30470", "/appdata", "secrets/mt_api_key", "standaard uit", "NIET GEVALIDEERD"):
        assert needle in doc, needle
    assert "Install via YAML" in doc and "geen docker compose" in doc  # alleen genoemd als wat je niet doet
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", doc)  # geen IP-adressen
    assert "latest`" not in doc.replace("nooit `latest`", "")


def test_openapi_paden_gelijk_aan_de_routes_van_de_server() -> None:
    spec = json.loads((REPO_ROOT / "docs" / "openapi" / "mt.openapi.json").read_text(encoding="utf-8"))
    paden = {(method.upper(), path) for path, ops in spec["paths"].items() for method in ops}
    assert paden == ROUTES
    assert "/v1/translate" not in spec["paths"]  # contractpad is /translate/v1/batch (B03 §F3.5.4)
    batch = spec["components"]["schemas"]["BatchRequest"]["properties"]
    assert (
        batch["segments"]["maxItems"] == 512 and batch["segments"]["items"]["properties"]["text"]["maxLength"] == 1000
    )


def test_verkeerde_gebruiker_stopt_met_een_duidelijke_nederlandse_fout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(mt_main.os, "getuid", lambda: 1000)
    monkeypatch.setattr(mt_main.os, "getgid", lambda: 1000)
    monkeypatch.setattr(mt_main.time, "sleep", lambda _s: None)
    with caplog.at_level(logging.ERROR, logger="mt"), pytest.raises(SystemExit) as stop:
        mt_main.become_568(tmp_path)
    assert stop.value.code == 78
    assert "draait als gebruiker 1000:1000" in caplog.text and "568" in caplog.text
