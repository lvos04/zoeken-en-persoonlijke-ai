# syntax=docker/dockerfile:1.7
# Vertaalapp mt (app_id mt, standaard uit): OPUS-MT en->nl via CTranslate2 int8, alleen CPU (S-P5-103, ADR-0019).
#
#   docker build -f deploy/mt/Dockerfile [--secret id=ca_bundle,src=<ca.crt>] -t mt:dev .
#
# Installatie uitsluitend als standaard TrueNAS Custom App (deploy/mt/CUSTOM_APP.md): image + tag, één poort
# 30470, één opslag -> /appdata. Geen YAML, geen wachtwoorden, geen verplichte variabelen.
# Bouwfase 'omzetten' = de eenmalige omzetting buiten de NAS (apps/mt/tools/omzetten.sh) in een wegwerpstap: haalt de
# bron op de vaste revisie, controleert elke sha256 en faalt als het artefact afwijkt van apps/mt/MODEL.json. Alleen
# de vijf artefactbestanden gaan naar de runtime: geen torch, geen transformers, geen omzettools.
# De app downloadt bij het starten niets en controleert het artefact opnieuw (fail-closed).
# PID 1 is de app zelf: als root alleen /appdata (en /appdata/secrets) aan 568:568, dan bounding set leeg, 568 en
# no_new_privs (contract §2.2/§10). De optionele BuildKit-secret 'ca_bundle' is alleen voor bouwomgevingen achter een
# TLS-proxy.

ARG PYTHON_IMAGE=mirror.gcr.io/library/python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

# ---------------------------------------------------------------- eenmalige omzetting (wegwerp, nooit in de runtime)
FROM ${PYTHON_IMAGE} AS omzetten
COPY apps/mt/MODEL.json /app/MODEL.json
COPY apps/mt/tools /app/tools
RUN --mount=type=secret,id=ca_bundle,required=false \
    if [ -s /run/secrets/ca_bundle ]; then export PIP_CERT=/run/secrets/ca_bundle SSL_CERT_FILE=/run/secrets/ca_bundle; fi; \
    sh /app/tools/omzetten.sh /app /werk /model

# ---------------------------------------------------------------- runtime-afhankelijkheden (alleen ctranslate2 + sentencepiece)
FROM ${PYTHON_IMAGE} AS deps
COPY apps/mt/requirements.lock /tmp/requirements.lock
RUN --mount=type=secret,id=ca_bundle,required=false \
    if [ -s /run/secrets/ca_bundle ]; then export PIP_CERT=/run/secrets/ca_bundle; fi; \
    pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore --prefix=/install \
        -r /tmp/requirements.lock

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE}
ARG VERSION=0.2.0
LABEL org.opencontainers.image.title="mt" \
      org.opencontainers.image.description="Vertaalapp mt: OPUS-MT en-nl via CTranslate2 (CPU), optioneel en standaard uit" \
      org.opencontainers.image.source="https://github.com/lvos04/zoeken-en-persoonlijke-ai" \
      org.opencontainers.image.licenses="GPL-3.0 AND CC-BY-4.0" \
      org.opencontainers.image.version="${VERSION}"
COPY --from=deps /install /usr/local
COPY --from=omzetten /model /usr/local/lib/mt/model
COPY apps/mt/MODEL.json apps/mt/NOTICE /usr/local/lib/mt/
COPY apps/mt/src/mt_app /usr/local/lib/mt/mt_app
# dezelfde healthcheck als de alles-in-één image: eerst naar 568 + no_new_privs, dan GET /readyz op SEARCH_AI_PORT
COPY deploy/allinone/healthcheck.py /usr/local/lib/mt/healthcheck.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/usr/local/lib/mt \
    MT_PORT=30470 SEARCH_AI_PORT=30470 MT_DATA_DIR=/appdata MT_LIB_DIR=/usr/local/lib/mt MT_THREADS=2
RUN set -eu; \
    groupadd -g 568 apps; useradd -u 568 -g 568 -M -d /tmp -s /usr/sbin/nologin apps; \
    mkdir -p /appdata; chown 568:568 /appdata; \
    find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true; \
    python -c "import importlib.util as u, sys; sys.exit(any(u.find_spec(m) for m in ('torch', 'transformers')))"; \
    python -c "import ctranslate2, sentencepiece, mt_app.server"; \
    python -c "from pathlib import Path; from mt_app.engine import verify_artifact; verify_artifact(Path('/usr/local/lib/mt/MODEL.json'), Path('/usr/local/lib/mt/model'))"
VOLUME ["/appdata"]
EXPOSE 30470
HEALTHCHECK --interval=30s --timeout=8s --start-period=60s --retries=3 \
  CMD ["python", "/usr/local/lib/mt/healthcheck.py"]
CMD ["python", "-m", "mt_app"]
