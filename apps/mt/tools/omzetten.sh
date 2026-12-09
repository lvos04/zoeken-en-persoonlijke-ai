#!/bin/sh
# Eenmalige omzetting van het vertaalmodel, ALLEEN buiten de NAS (zie omzetten.py en docs/mt-model.md).
#   omzetten.sh <map met MODEL.json en tools/> <werkmap> <uitvoermap>
# Draait in een wegwerpcontainer op de vaste basisimage uit MODEL.json: lokaal onder docker-build.lock, of als
# bouwfase 'omzetten' van deploy/mt/Dockerfile. Installeert de omzetset (torch, transformers) alleen daar.
set -eu
app="$1"
pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore -q \
  -r "$app/tools/converter-requirements.txt"
python -I "$app/tools/omzetten.py" "$app/MODEL.json" "$2" "$3"
