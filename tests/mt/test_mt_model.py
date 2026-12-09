"""Herkomst, licentie en artefactcontrole van het vertaalmodel (S-P5-103, B03-044 deel image en artefact).

``MODEL.json`` is de enige bron: bronrevisie, sha256 van invoer en artefact, converter- en bibliotheekversies, het
omzetcommando en de licentie. De echte motor (CTranslate2) wordt alleen getest als het omgezette artefact er is
(``MT_MODEL_DIR``; in de CI doet de rooktest van de image dat met het echte artefact)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mt_app.engine import EngineError, artifact_sha256, load_engine, sha256_file, verify_artifact

from .conftest import REAL_MODEL_JSON, REPO_ROOT, FakeEngine, make_artifact

MODEL: dict[str, Any] = json.loads(REAL_MODEL_JSON.read_text(encoding="utf-8"))
TOOLS = REPO_ROOT / "apps" / "mt" / "tools"
HEX64 = re.compile(r"[0-9a-f]{64}")


def _omzetten() -> Any:
    spec = importlib.util.spec_from_file_location("mt_omzetten", TOOLS / "omzetten.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_herkomst_exact_de_revisie_en_versies_uit_het_werkpakket() -> None:
    bron = MODEL["bron"]
    assert bron["repository"] == "Helsinki-NLP/opus-mt-en-nl"
    assert bron["revisie"] == "8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31"  # B03-044: HF-revisie 8aad73b3
    assert {"config.json", "pytorch_model.bin", "source.spm", "target.spm", "vocab.json"} <= set(bron["bestanden"])
    assert all(HEX64.fullmatch(v) for v in bron["bestanden"].values())
    om = MODEL["omzetting"]
    assert om["converter"] == "ct2-transformers-converter" and om["versies"]["ctranslate2"] == "4.8.5"
    assert "@sha256:" in om["basisimage"] and "NAS" in om["waar"]
    assert MODEL["artefact"]["kwantisatie"] == "int8"


def test_licentie_strengste_lezing_cc_by_4_met_naamsvermelding_ook_in_notice() -> None:
    lic = MODEL["licentie"]
    assert lic["spdx"] == "CC-BY-4.0" and "apache-2.0" in lic["toelichting"]
    assert "Helsinki-NLP" in lic["naamsvermelding"] and "Tiedemann" in lic["naamsvermelding"]
    notice = (REPO_ROOT / "apps" / "mt" / "NOTICE").read_text(encoding="utf-8")
    for needle in (
        "CC BY 4.0",
        "Helsinki-NLP/opus-mt-en-nl",
        MODEL["bron"]["revisie"],
        MODEL["artefact"]["sha256"],
        "CTranslate2",
        "SentencePiece",
    ):
        assert needle in notice, needle
    inventaris = (REPO_ROOT / "docs" / "mt-model.md").read_text(encoding="utf-8")
    assert "Licentie-inventaris" in inventaris and "CC-BY-4.0" in inventaris


def test_artefact_sha256_consistent_en_gelijk_aan_sha256sum() -> None:
    files = MODEL["artefact"]["bestanden"]
    assert set(files) == {"config.json", "model.bin", "shared_vocabulary.json", "source.spm", "target.spm"}
    assert artifact_sha256(files) == MODEL["artefact"]["sha256"]
    lines = "".join(f"{files[n]}  {n}\n" for n in sorted(files))
    assert hashlib.sha256(lines.encode()).hexdigest() == MODEL["artefact"]["sha256"]
    # de spm-bestanden worden ongewijzigd meegekopieerd
    assert files["source.spm"] == MODEL["bron"]["bestanden"]["source.spm"]
    assert files["target.spm"] == MODEL["bron"]["bestanden"]["target.spm"]


def test_omzetscript_gebruikt_exact_het_commando_en_de_hashfunctie_uit_model_json() -> None:
    mod = _omzetten()
    assert MODEL["omzetting"]["commando"] == mod.COMMANDO
    files = MODEL["artefact"]["bestanden"]
    assert mod.artifact_sha256(files) == artifact_sha256(files)
    sh = (TOOLS / "omzetten.sh").read_text()
    assert "converter-requirements.txt" in sh and "omzetten.py" in sh
    req = (TOOLS / "converter-requirements.txt").read_text()
    for pin in ("ctranslate2==4.8.5", "transformers==5.22.2", "torch==2.15.0+cpu", "sentencepiece==0.2.3"):
        assert re.search(rf"^{re.escape(pin)}$", req, flags=re.M), pin
    assert all("==" in r for r in req.splitlines() if r and not r.startswith(("#", "--")))


def test_omzetscript_weigert_een_afwijkend_bronbestand(tmp_path: Path) -> None:
    werk = tmp_path / "werk" / "bron"
    werk.mkdir(parents=True)
    for name in MODEL["bron"]["bestanden"]:
        (werk / name).write_bytes(b"niet het echte bestand")  # al aanwezig: geen download
    res = subprocess.run(
        [
            "python3",
            "-I",
            str(TOOLS / "omzetten.py"),
            str(REAL_MODEL_JSON),
            str(tmp_path / "werk"),
            str(tmp_path / "uit"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1 and "FOUT: bronbestand" in res.stderr
    assert not (tmp_path / "uit").exists()


def test_verify_artifact_klopt_en_elke_afwijking_faalt_dicht(tmp_path: Path) -> None:
    model_json, model_dir = make_artifact(tmp_path)
    assert verify_artifact(model_json, model_dir)["model_id"] == "opus-mt-en-nl"
    target = model_dir / "config.json"
    original = target.read_bytes()
    target.unlink()
    target.symlink_to(model_dir / "source.spm")
    with pytest.raises(EngineError) as err:
        verify_artifact(model_json, model_dir)
    assert err.value.code == "model_sha256_afwijkend"
    target.unlink()
    target.write_bytes(original)
    m = json.loads(model_json.read_text())
    m["artefact"]["sha256"] = "0" * 64  # geheel klopt niet met de bestanden
    model_json.write_text(json.dumps(m))
    with pytest.raises(EngineError) as err:
        verify_artifact(model_json, model_dir)
    assert err.value.code == "modelbeschrijving_ongeldig"


def test_load_engine_meldt_een_motor_die_niet_laadt_zonder_tekst(tmp_path: Path) -> None:
    model_json, model_dir = make_artifact(tmp_path)

    def kapot(d: Path, t: int) -> FakeEngine:
        raise RuntimeError("geheime details")

    with pytest.raises(EngineError) as err:
        load_engine(model_json, model_dir, 2, kapot)
    assert err.value.code == "motor_laadt_niet" and "geheime details" not in str(err.value)


ECHT = os.environ.get("MT_MODEL_DIR", "")


@pytest.mark.skipif(
    not ECHT, reason="echt artefact niet aanwezig (MT_MODEL_DIR); de rooktest van de image dekt dit in de CI"
)
def test_echte_ctranslate2_motor_met_het_omgezette_artefact() -> None:
    from mt_app.engine import Ct2Engine

    model_dir = Path(ECHT)
    assert sha256_file(model_dir / "model.bin") == MODEL["artefact"]["bestanden"]["model.bin"]
    engine, model = load_engine(REAL_MODEL_JSON, model_dir, 2, Ct2Engine)
    out = engine.translate(["The weather is nice today.", "Where is the train station?"], 4, 256)
    assert len(out) == 2 and all(o.strip() for o in out)
    assert out[0] != "The weather is nice today." and model["artefact"]["sha256"] == MODEL["artefact"]["sha256"]
