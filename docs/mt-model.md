# Vertaalapp `mt`: model, herkomst en licentie

Stap S-P5-103 (B03-044, deel image en artefact). Besluiten: BG-06, BG-18 en Z-16 (contract 1.4 §1.1); ADR-0019 van
ai-server-manager. Eigenaar van de app is deze repo, met de vaste `app_id` `mt` (contract §2).

## Wat de app doet

- Vertaalt Engels naar Nederlands met OPUS-MT via CTranslate2 (int8, alleen CPU). Standaard uit; alleen installeren
  als je machinevertaling wilt.
- Interface `/translate/v1` volgens B03 §F3.5.4: `GET /healthz`, `GET /readyz`, `GET /translate/v1/models` en
  `POST /translate/v1/batch`. OpenAPI: `docs/openapi/mt.openapi.json`.
- Grenzen: hooguit 1 MiB per verzoek (vóór routering en aanmelding, ook chunked: 413), hooguit 512 segmenten,
  hooguit 1000 tekens per tekstveld, `beam_size` 1–8, `max_length` 1–512; alles daarbuiten 422. Eén batch tegelijk:
  een tweede krijgt 503 `busy` met `Retry-After`.
- Aanmelding: `Authorization: Bearer <geheim>`. Het geheim maakt de app bij de eerste start zelf aan in
  `/appdata/secrets/mt_api_key` (0600, eigenaar 568; pad wijzigbaar met `MT_API_KEY_FILE`). Vergelijken gebeurt
  constant-time over de sha256 van beide kanten. Zonder of met een verkeerd geheim: 401.
- Logs bevatten alleen methode, pad, status en duur: nooit tekst, nooit het geheim.
- Geen uitgaand verkeer: de app downloadt niets en zet niets om. Het artefact zit in de image.

## Herkomst (`apps/mt/MODEL.json`)

| Veld | Waarde |
|---|---|
| Bron | `Helsinki-NLP/opus-mt-en-nl`, revisie `8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31` (2023-08-16) |
| Invoer | sha256 per bronbestand (`config.json`, `pytorch_model.bin`, `source.spm`, `target.spm`, `vocab.json`, …) |
| Omzetting | `ct2-transformers-converter --model {bron} --output_dir {uit} --quantization int8 --copy_files source.spm target.spm` |
| Versies | CTranslate2 4.8.5, transformers 5.22.2, torch 2.15.0+cpu, SentencePiece 0.2.3 (volledige set: `apps/mt/tools/converter-requirements.txt`) |
| Artefact | 5 bestanden, 79 MiB; sha256 van het geheel `617ef0b8e7be5190bd3842c863416bde04cde3bef0ee03c73890ec3abd4c0d2d` (`sha256sum * \| sha256sum` in de modelmap) |

### Eenmalig omzetten, alleen buiten de NAS

Het omzetten vraagt torch en transformers. Die horen nooit in de mt-image en nooit op de NAS. De omzetting draait
daarom in een wegwerpcontainer op de vaste basisimage, op de ontwikkelmachine onder `docker-build.lock`:

```bash
flock .lokaal/docker-build.lock nice -n 10 docker run --rm \
  -v "$PWD/zoeken-en-persoonlijke-ai/apps/mt:/app:ro" -v "<werkmap>:/w" \
  <basisimage uit MODEL.json> sh /app/tools/omzetten.sh /app /w/werk /w/uit
```

`omzetten.py` controleert eerst de sha256 van elk bronbestand en stopt bij een afwijking. Daarna zet het om en
vergelijkt het elk artefactbestand en het geheel met `MODEL.json`. Op 2026-12-09 is de omzetting twee keer
onafhankelijk gedaan (tweede keer met een nieuwe download): beide keren hetzelfde artefact. De bouwfase `omzetten` van
`deploy/mt/Dockerfile` herhaalt dezelfde stap in de CI en laat de build falen als het artefact afwijkt; de
runtime-image neemt alleen de vijf artefactbestanden over.

### Controle bij het starten (fail-closed)

Bij elke start controleert de app elk artefactbestand en het geheel tegen `MODEL.json`. Ontbreekt een bestand, staat
er een bestand bij of wijkt één byte af, dan laadt de motor niet: `/readyz` geeft 503 met de reden
(`model_ontbreekt`, `model_sha256_afwijkend`, `model_onleesbaar`, `modelbeschrijving_ongeldig`) en vertalen geeft 503
`engine_unavailable`. Daarna volgt een zelftest met de vaste testzin uit `MODEL.json`; een lege of onvertaalde uitvoer
houdt de app ook niet-ready (`zelftest_mislukt`).

## Licentie-inventaris (app `mt`)

| Onderdeel | Licentie | Waar |
|---|---|---|
| OPUS-MT en-nl (artefact) | CC-BY-4.0 (strengste lezing; de modelkaart noemt apache-2.0) | in de image, naamsvermelding in `NOTICE` |
| CTranslate2 4.8.5 | MIT | runtime |
| SentencePiece 0.2.3 | Apache-2.0 | runtime |
| NumPy 2.5.4 | BSD-3-Clause | runtime (afhankelijkheid van CTranslate2) |
| PyYAML 6.0.4 | MIT | runtime (afhankelijkheid van CTranslate2) |
| torch, transformers | BSD-3-Clause, Apache-2.0 | alleen omzetset, nooit in de image |

De naamsvermelding staat in `apps/mt/NOTICE` en in de image onder `/usr/local/lib/mt/NOTICE`.

## Wat NIET GEVALIDEERD is

Installatie als Custom App op de NAS, geheugen- en CPU-gebruik op de NAS, vertaalsnelheid op de NAS en het netwerklog
op het thuisnetwerk. De gepubliceerde image (tag en digest) volgt met de release; daarna vult S-P5-86 de digest in de
catalogus in.
