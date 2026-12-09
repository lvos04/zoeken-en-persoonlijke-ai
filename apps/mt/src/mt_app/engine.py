"""Vertaalmotor van de app ``mt``: artefactcontrole tegen ``MODEL.json`` en de CTranslate2-adapter.

- :func:`verify_artifact` controleert vóór het laden elk artefactbestand en het geheel tegen ``MODEL.json``. Ontbreekt
  er iets, staat er een bestand bij of wijkt één sha256 af, dan :class:`EngineError` (fail-closed: niet ready).
- :class:`Engine` is de smalle, deterministische interface; tests gebruiken een eigen implementatie, de image
  :class:`Ct2Engine` (alleen ``ctranslate2`` en ``sentencepiece``, CPU, int8; nooit torch of transformers).
- :func:`load_engine` = controleren, laden en een zelftest met de vaste testzin uit ``MODEL.json``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol


class EngineError(RuntimeError):
    """Motor niet bruikbaar; ``code`` is een vaste reden voor ``/readyz`` (nooit tekst van een verzoek)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Engine(Protocol):
    def translate(self, texts: list[str], beam_size: int, max_length: int) -> list[str]: ...


EngineFactory = Callable[[Path, int], Engine]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def artifact_sha256(files: dict[str, str]) -> str:
    """sha256 van de regels ``<sha256>  <naam>`` op naam gesorteerd: gelijk aan ``sha256sum * | sha256sum``."""
    return hashlib.sha256("".join(f"{files[n]}  {n}\n" for n in sorted(files)).encode()).hexdigest()


def verify_artifact(model_json: Path, model_dir: Path) -> dict[str, Any]:
    """Geeft de modelbeschrijving terug als het artefact exact klopt; anders :class:`EngineError`."""
    try:
        model: dict[str, Any] = json.loads(model_json.read_text(encoding="utf-8"))
        expected: dict[str, str] = model["artefact"]["bestanden"]
        total = model["artefact"]["sha256"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise EngineError("modelbeschrijving_ongeldig", f"MODEL.json onleesbaar: {type(exc).__name__}") from None
    if not expected or not total or artifact_sha256(expected) != total:
        raise EngineError("modelbeschrijving_ongeldig", "MODEL.json noemt geen consistent artefact")
    if not model_dir.is_dir():
        raise EngineError("model_ontbreekt", f"modelmap {model_dir} ontbreekt")
    try:
        present = {p.name for p in model_dir.iterdir()}
        if present != set(expected):
            raise EngineError(
                "model_ontbreekt",
                f"modelmap wijkt af: ontbreekt {sorted(set(expected) - present)}, "
                f"extra {sorted(present - set(expected))}",
            )
        for name, digest in expected.items():
            path = model_dir / name
            if path.is_symlink() or not path.is_file() or sha256_file(path) != digest:
                raise EngineError("model_sha256_afwijkend", f"sha256 van {name} wijkt af van MODEL.json")
    except OSError as exc:  # bijv. PermissionError: anders stopt prepare() stil op bezig_met_laden
        raise EngineError("model_onleesbaar", f"modelmap onleesbaar: {type(exc).__name__}") from None
    return model


class Ct2Engine:
    """CTranslate2 int8 op de CPU met de SentencePiece-modellen van het artefact (zelfde stappen als de F3-meting)."""

    def __init__(self, model_dir: Path, threads: int) -> None:
        import ctranslate2
        import sentencepiece

        self._translator = ctranslate2.Translator(
            str(model_dir), device="cpu", compute_type="int8", inter_threads=1, intra_threads=threads
        )
        self._source = sentencepiece.SentencePieceProcessor(model_file=str(model_dir / "source.spm"))
        self._target = sentencepiece.SentencePieceProcessor(model_file=str(model_dir / "target.spm"))

    def translate(self, texts: list[str], beam_size: int, max_length: int) -> list[str]:
        tokens = [[*self._source.encode(t, out_type=str), "</s>"] for t in texts]
        results = self._translator.translate_batch(
            tokens, beam_size=beam_size, max_decoding_length=max_length, max_batch_size=32
        )
        return [str(self._target.decode([t for t in r.hypotheses[0] if t != "</s>"])) for r in results]


def load_engine(
    model_json: Path, model_dir: Path, threads: int, factory: EngineFactory
) -> tuple[Engine, dict[str, Any]]:
    model = verify_artifact(model_json, model_dir)
    try:
        engine = factory(model_dir, threads)
        source = model["zelftest"]["bron"]
        out = engine.translate([source], 4, 256)
    except EngineError:
        raise
    except Exception as exc:  # motor laadt niet: niet ready, geen tekst in de melding
        raise EngineError("motor_laadt_niet", f"motor laden of zelftest mislukt: {type(exc).__name__}") from None
    if len(out) != 1 or not out[0].strip() or out[0].strip() == source.strip():
        raise EngineError("zelftest_mislukt", "zelftest gaf geen bruikbare vertaling")
    return engine, model
