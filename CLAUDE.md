# CLAUDE.md: zoeken-en-persoonlijke-ai

Algemene regels: de CLAUDE.md van de werkmap (repo orchestrator).

## Wat dit is

Persoonlijke zoekmachine B07 (bronselectie, toestemming, ACL vóór ranking, intrekken met purge) en later spraak en AI
(B15). Niet-gebouwde functies geven `501 capability_unavailable`. Eigenaar van de optionele app `mt`. Python 3.12,
FastAPI, Alembic, PostgreSQL 16 met pgvector (ingebouwd in het image).

## Mappen

- `apps/api/src/search_ai/`: `search/` (`acl`, `fulltext`, `semantic`, `vector`, `rls`, `retention`, `revocations`, `ingest/`),
  `voice/`, `security/` (`vault`, `secrets`, `pins`, `auth`), Hub-koppeling (`enrollment.py`, `events.py`, `hublink.py`,
  `worker.py`), `status_page.py`, `peil.py`; migraties in `apps/api/alembic`.
- `tests/` (`e2e` met simulators voor Hub, Immich en Jellyfin; `interop`; `ui`; unit en integratie in `apps/api/tests`),
  `deploy/` (`allinone`, `manifest`, `truenas`), `docs/` (`TESTRAPPORT.md`, `openapi`, `platform-v2`, `adr`),
  `design/ontwerptaal/` (Peil-kopie).

## Commando's (zoals de CI, `.forgejo/workflows/ci.yml`)

- `make lint` (ruff check, format --check, mypy in `apps/api`; ruff ook op `tests/e2e`, `tests/interop`, `tests/ui`, `deploy/allinone`).
- `make test` (`pytest -q` in `apps/api`; de CI draait dit als gebruiker `nobody` voor de healthcheckproef), `make e2e`
  (`pytest -q tests/e2e -p no:cacheprovider`), `make ui` en `make ui-echt` (Peil-controles), `make openapi` (meecommitten).
- Strikte manifestvalidatie met de gepinde validator, migraties op en neer, `pip-audit`, `make image`, `make smoke`.

## Zwaar (stackslot)

Alles met PostgreSQL en pgvector (`make test`, `make e2e`, via `.forgejo/testdatabase.sh`), `make ui` en `make ui-echt`
(Chromium, axe-core), `make image` en `make smoke` (docker). Via `.lokaal/stackslot nice -n 10 <cmd>`. Lint en mypy zijn licht.

## Interfaces (deel 2 van het projectoverzicht)

- **Hub:** enrollment, events en connector (`/connector/v1/*`, `/healthz`, `/readyz`); geen extra Hub-routes.
- **Pins en kopieën:** validatorpin (appstore-en-fork) in `ci.yml`; contractkopie 1.3 met `BRON_COMMIT` in
  `apps/api/tests/unit/test_contract_kopie.py`; Peil-kopie met commit in de kop van `design/ontwerptaal/statuspagina.html`.
  Nooit lokaal aanpassen; bijwerken is een orchestratiestap (skill `contractkopie-pins`).
- Brondiensten (Immich, Jellyfin) worden in tests alleen gesimuleerd.
- Optionele modelapps (`stt`, `tts`, `ollama`, `mt`) staan op digest in het contract.

## Valkuilen

- Intrekken met purge raakt ook zoekgeschiedenis en back-ups (`search/revocations.py`); dumps hebben een rechtencontrole
  (`migrations.py`). ACL moet vóór ranking gelden; verander die volgorde nooit.
- Geheimbestand-ACL (`security/secrets.py`) en Hub-link zijn één van vijf uiteengelopen varianten; herstel bereikt de andere niet.
- De healthcheckproef in de CI draait bewust als `nobody`; draai `make test` lokaal niet als root zonder die context te begrijpen.
- Niet-gebouwde B15-functies moeten `501 capability_unavailable` blijven geven, niet stil niets doen.
- Niets op een echte NAS gevalideerd; alleen simulators.

## CI-belasting

- **Snelle set** (elke push, ook `ccr-*` en `rol/*`): job `python` (lint, mypy, unit en integratie, migraties, OpenAPI-drift,
  dienst-E2E, manifest met de gepinde validator, pip-audit, contract- en Peil-drift).
- **Volledige set** (ook `statuspagina-ui` en `image` met rooktest): bij een PR, een push naar `main` of `hotfix-*`, en
  handmatig (`workflow_dispatch`). De releasepoort (`release.yml`, tags) is ongewijzigd.
- **Padfilter** (`paths-ignore` op push en PR): alleen `.lokaal/**`, `CLAUDE.md`, `README.md`, `CHANGELOG.md`, `docs/adr/**`,
  `docs/TESTRAPPORT.md` en `docs/screenshots/**`. Leest een test of job een bestand, haal het dan uit de lijst.
- **Afvinkroute:** een groene push-run op ccr bewijst alleen de snelle set. Definitief afvinken op ccr vereist
  `.lokaal/forgejo/ci.sh start zoeken-en-persoonlijke-ai ccr-c133d7a0-kuz1cv ci.yml` en daarna
  `VOLLEDIG=1 .lokaal/forgejo/ci.sh wacht zoeken-en-persoonlijke-ai <getoonde tip-sha>`, of de groene PR.
  Nooit `release.yml` dispatchen. Een handmatige run wordt niet geannuleerd door een nieuwe push.
- **`[skip ci]`** alleen bij commits zonder code- of configwijziging (bijv. alleen tekst in docs).
