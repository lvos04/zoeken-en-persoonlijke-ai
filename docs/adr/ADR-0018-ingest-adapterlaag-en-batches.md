# ADR-0018 — Ingest: adapterlaag, bestandenadapter en batchgrenzen

Status: aanvaard · Datum: 2026-11-28 · Fase: P5 (stap S-P5-10) · Excel: B07-002, I25-25-02
Bouwt voort op: ADR-0003 (toestemming en ACL), ADR-0004 (padenallowlist), ADR-0005 (intrekken = opschonen),
ADR-0007 (datamodel), ADR-0010 (symlinks in het bronpad).

## Context
Tot nu toe gaf `POST /search/v1/reindex` eerlijk `501 capability_unavailable`; de index werd in tests met de hand
gevuld. B07-002 vraagt een ingest via adapters met hash/ETag, redactie van geheimen en uitsluiting van bestanden,
alleen-lezen bronnen en een indexstatus met de laatste run en de mislukte bestanden.

## Besluit
1. **Adapterlaag** `search_ai/search/ingest/`: één regel per bronsoort uit `SOURCE_KINDS` in `ADAPTERS`. Een adapter
   levert per document een stabiele sleutel (`document_ref.external_id`), tekst, metadata, een hash (sha256) en een
   ETag, en het wijzigingsmoment. Gebouwd is alleen `files`; `immich`, `jellyfin` en `logs` staan op `None` en
   herindexeren geeft voor die soorten `501 capability_unavailable` (`search.ingest.<soort>`) zonder run
   (S-P5-11, S-P5-12).
   *Aanvulling S-P5-11 (ADR-0020):* `immich` (alleen metadata) en `logs` (bestandenadapter, fragmenten per regel)
   zijn gebouwd; alleen `jellyfin` staat nog op `None`.
2. **Bestandenadapter** vindt bestanden alleen met `PathGuard` en `iter_candidates` (geen symlinks, vaste
   uitsluitingen, echte pad opnieuw gecontroleerd). Vlak vóór het lezen controleert hij het pad nogmaals
   (`check_real`) en opent hij het map voor map vanaf de leeswortel (`openat` met `O_NOFOLLOW`, mappen met
   `O_DIRECTORY`); daarna moet het echte pad van de fd (`/proc/self/fd`) binnen het bronpad liggen. Een bestand of
   tussenliggende map die intussen door een symlink is vervangen, wordt niet gelezen (geen race tussen controle en
   openen; review R-VEILIG-1).
   Overgeslagen met een reden: `binair` (NUL-byte in de eerste 8 KiB), `geen_tekst` (geen UTF-8), `te_groot`
   (`ingest_max_file_bytes`, standaard 5 MiB), `symlink`, `uitgesloten`, `geen_gewoon_bestand`, `onleesbaar`.
   Vóór de eerste batch moet elk bronpad een echte map zijn en, met `require_readonly_mounts` (standaard aan), een
   alleen-lezen koppeling; anders faalt de run (`bron_niet_bereikbaar`, `niet_alleen_lezen`) zonder iets te lezen of
   te verwijderen. De adapter schrijft nooit in de bron.
3. **Redactie** (`redact.redact_document_text`) vóórdat tekst in `chunk` komt: toewijzingen als `password=…`,
   `api_key: …`, `"wachtwoord": "…"`, `DB_PASS=…`, `pass: …`, `pwd=…`, `Authorization: Basic …` (schema en waarde),
   `Bearer …`, JWT's, GitHub-tokens (`ghp_…`, `github_pat_…`), private-key-blokken en wachtwoorden in URL's worden
   `***`. Redactie blijft heuristisch; `.env`, sleutelbestanden en `.ssh` worden al niet gelezen.
4. **Scopes:** alleen met `content.read` wordt inhoud gelezen en gesneden; met alleen `metadata.read` ontstaan
   documentverwijzingen (naam, grootte, tijd) zonder fragmenten. Embeddings maakt de ingest niet (geen lokaal model,
   BG-06 open).
5. **Aanvragen:** `POST /search/v1/reindex` (beheerder, `Idempotency-Key`) vergrendelt de bronrij, eist een actieve,
   niet-verlopen toestemming en een actieve bron (anders `409 geen_toestemming`) en geeft `202` met een run
   (`kind = ingest`, `queued`). Bestaat er al een wachtende of lopende run voor de bron, dan krijgt het verzoek die
   run terug (`nieuw: false`): hooguit één run per bron.
6. **Uitvoeren:** nieuwe worker-stap `ingest_step` in `Worker.run_once`, na het huishouden. Batches van
   `ingest_batch_files` (standaard 50) bestanden per transactie, zo veel batches als binnen
   `ingest_step_budget_s` (standaard 5 s) per ronde passen. Vergrendeling altijd in de volgorde bronrij (`FOR SHARE`)
   → run (`FOR UPDATE SKIP LOCKED`); zo wacht een intrekking (`FOR UPDATE` op de bron) tot de batch klaar is en
   kunnen ze niet op elkaar vastlopen.
7. **Hervatten:** de bestanden komen in een vaste volgorde (per map eerst de bestanden, dan de submappen, gesorteerd);
   het hervatpunt staat als sorteersleutel in `index_run.error_detail.cursor`. Een nieuwe ronde loopt de mappen
   opnieuw af en gaat verder ná die sleutel. Geen migratie nodig: `error_detail` (JSONB) bestond al en wordt door
   `run_dict`, de connector en het bewijs niet getoond.
8. **Controle per batch:** vóór elke batch opnieuw `service.active_consent` (en de vervaltijd). Is de toestemming weg,
   dan stopt de run (`failed`, `geen_toestemming`) en verwijdert `service.purge_source` de afgeleide data
   (reden `toestemming_weg_tijdens_ingest`). Een gepauzeerde bron stopt de run zonder opschonen
   (`bron_niet_actief`).
9. **Wijzigingsdetectie:** ETag (grootte + wijzigingstijd) gelijk → niet opnieuw lezen; sha256 gelijk → niet opnieuw
   snijden. Een gewijzigd document krijgt nieuwe fragmenten (oude fragmenten en hun embeddings eerst weg,
   `version + 1`); de andere documenten blijven onaangeroerd. Elk gezien document krijgt `indexed_at`; na een
   volledige loop verliezen documenten met een oudere `indexed_at` hun `document_ref`, `chunk`, `embedding` en
   `transcript_ref`. Was de loop niet volledig (afgekapt op `ingest_max_files` of een onleesbare map), dan wordt niets
   als verdwenen behandeld (`verwijderen_overgeslagen`). Het bestand op schijf wordt nooit aangeraakt.
10. **Fragmenten:** vaste grootte `ingest_chunk_chars` (1000 tekens) met overlap `ingest_chunk_overlap` (200),
    uniek op (document, volgnummer); `chunk.tsv` berekent PostgreSQL zelf.
11. **Indexstatus:** `GET /search/v1/sources/{id}/runs` geeft `laatste_indexrun` en per ingest-run de tellers
    (nieuw, gewijzigd, ongewijzigd, verwijderd, nieuwe fragmenten, overgeslagen per reden). De namen van overgeslagen
    bestanden (`mislukte_bestanden`, hooguit 200 per run) ziet alleen de eigenaar; een beheerder krijgt
    `mislukte_bestanden_verborgen: true` (ADR-0003 punt 5). Opschonen (`purge_source`) maakt `error_detail` van de
    ingest-runs van de bron leeg: ook die namen zijn afgeleid van de bron.
12. **Documenten** krijgen de classificatie en eigenaar van de bron, `visibility = 'source'` en
    `kid_safe = kid_allowed` van de bron (een kinderbron kan nooit `sensitive` zijn, database-CHECK). `uri` blijft
    leeg: het containerpad is intern.

## Grenzen (bewust)
- Elke workerronde loopt de mappen opnieuw af tot het hervatpunt (alleen `lstat`, geen inhoud). Bij zeer grote shares
  kost dat per ronde extra tijd; opwaarderen naar een opgeslagen lijst per run als metingen op de NAS dat nodig maken.
- Discover (`search.ingest`) en de statuspagina melden de ingest nog niet; dat is stap S-P5-24.
- Doorlooptijd op echte hoeveelheden en echte alleen-lezen datasets op de NAS: NIET GEVALIDEERD (echte NAS, D02).

## Gevolgen
- `POST /search/v1/reindex` geeft `202` in plaats van `501` voor bestandsbronnen; de zoekroute en het
  privacyoverzicht melden `ingest: beschikbaar voor files; capability_unavailable voor immich, jellyfin, logs`.
- Geen schemawijziging en geen migratie.
