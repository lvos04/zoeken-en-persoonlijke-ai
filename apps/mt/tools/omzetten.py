"""Eenmalige omzetting van OPUS-MT en->nl naar CTranslate2 int8, ALLEEN buiten de NAS (S-P5-103, ADR-0019).

Draait in een wegwerpcontainer met de omzetset (``converter-requirements.txt``: torch, transformers, ctranslate2):
op de ontwikkelmachine onder ``docker-build.lock`` of in de bouwfase ``omzetten`` van ``deploy/mt/Dockerfile`` in de
CI. Nooit in de mt-image zelf en nooit op de NAS: de runtime-image bevat geen torch en geen transformers.

    python -I omzetten.py <MODEL.json> <werkmap> <uitvoermap>

1. Haalt de bronbestanden op de vaste revisie uit ``MODEL.json`` en controleert elke sha256 (afwijking: stop).
2. Zet om met exact ``COMMANDO`` (zelfde tekst als ``omzetting.commando`` in ``MODEL.json``; een test bewaakt dat).
3. Berekent de sha256 per artefactbestand en van het geheel. Staan die al in ``MODEL.json``, dan moet alles
   gelijk zijn (anders stop: de omzetting is dan niet herhaalbaar); staan ze er nog niet, dan worden ze getoond
   zodat ze één keer in ``MODEL.json`` komen.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

COMMANDO = "ct2-transformers-converter --model {bron} --output_dir {uit} --quantization int8 --copy_files source.spm target.spm"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def artifact_sha256(files: dict[str, str]) -> str:
    """sha256 van de regels ``<sha256>  <naam>`` op naam gesorteerd: gelijk aan ``sha256sum * | sha256sum``."""
    lines = "".join(f"{files[n]}  {n}\n" for n in sorted(files))
    return hashlib.sha256(lines.encode()).hexdigest()


def main() -> int:
    manifest_path, work, out = (Path(a) for a in sys.argv[1:4])
    model = json.loads(manifest_path.read_text(encoding="utf-8"))
    bron = model["bron"]
    src = work / "bron"
    src.mkdir(parents=True, exist_ok=True)
    for name, expected in bron["bestanden"].items():
        target = src / name
        if not target.exists():
            url = f"https://huggingface.co/{bron['repository']}/resolve/{bron['revisie']}/{name}"
            with urllib.request.urlopen(url, timeout=120) as resp, target.open("wb") as fh:
                while block := resp.read(1 << 20):
                    fh.write(block)
        got = sha256_file(target)
        if got != expected:
            print(f"FOUT: bronbestand {name} heeft sha256 {got}, verwacht {expected}", file=sys.stderr)
            return 1
    # de converter maakt de uitvoermap zelf (een bestaande map weigert hij)
    subprocess.run(COMMANDO.format(bron=src, uit=out).split(), check=True, cwd=src)
    files = {p.name: sha256_file(p) for p in sorted(out.iterdir()) if p.is_file()}
    total = artifact_sha256(files)
    print(json.dumps({"bestanden": files, "sha256": total}, indent=2))
    expected_art = model["artefact"]
    if expected_art.get("sha256"):
        if files != expected_art["bestanden"] or total != expected_art["sha256"]:
            print("FOUT: artefact wijkt af van MODEL.json (omzetting niet herhaalbaar)", file=sys.stderr)
            return 1
        print("artefact gelijk aan MODEL.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
