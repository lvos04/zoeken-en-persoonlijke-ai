# ADR-0019 — I14-14-03: rijbeveiliging in de database met een aparte querierol (aanvulling op ADR-0003)

Status: aanvaard · Datum: 2026-11-28 · Fase: P5 (S-P5-15) · Excel: I14-14-03

## Context
ADR-0003 legde de gebruikers-ACL vast als `WHERE`-voorwaarde (`acl.document_condition`) vóór ranking en stelde
PostgreSQL Row Level Security (RLS) als tweede slot uit: de ingebouwde database heeft één rol, `search_ai`, en die is
superuser (de `initdb -U search_ai` in `deploy/allinone/supervisor.py`, functie `init_database`). RLS geldt nooit voor
een superuser en ook niet voor de tabeleigenaar (tenzij `FORCE`). Een zoekquery die per ongeluk zonder de
`WHERE` wordt geschreven, zou dan alles zien (valkuil V-055).

Vastgesteld met `grep -rn -i 'CREATE ROLE\|createuser\|POSTGRES_USER' deploy/allinone/ apps/api/src/search_ai/`:
geen treffer. Er was geen tweede rol; alleen `initdb` maakt de eigenaarsrol.

## Besluit
1. **Migratie 0004** (`apps/api/alembic/versions/0004_rijbeveiliging_querierol.py`) maakt de rol
   `<database>_query` (in de image `search_ai_query`): `LOGIN`, `NOSUPERUSER`, `NOBYPASSRLS`, `NOCREATEROLE`,
   `NOCREATEDB`, `NOINHERIT`, eigenaar van niets en lid van geen enkele rol. Bestaat de rol al, dan zet de migratie
   die eigenschappen opnieuw; is hij lid van een andere rol, dan stopt de migratie met een fout. De rol maakt de
   migratie zelf (als eigenaarsrol, die in de image superuser is); de entrypoint verandert niet. De rolnaam hangt aan
   de database, zodat testdatabases in één gedeelde cluster elkaar niet raken.
2. **Rechten:** alleen `CONNECT`, `USAGE` op het schema en `SELECT` op de zoektabellen: `document_ref`, `chunk`,
   `embedding`, `transcript_ref` en de tabellen die het beleid en de zoekquery lezen (`index_source`,
   `privacy_consent`, `connector_permission`, `access_scope`). Geen schrijfrecht, geen zoekgeschiedenis, geen audit.
3. **RLS aan** op `document_ref`, `chunk`, `embedding` en `transcript_ref`, met één `SELECT`-beleid
   `zoek_querierol_lezen`. Op `document_ref` drukt het dezelfde regels uit als `acl.document_condition`: actieve bron
   met geldige toestemming en actieve scope; ACL-regel voor de gebruiker (`sub`) of een van zijn rollen;
   `visibility='owner'` alleen voor de eigenaar; kinderprofiel alleen `kid_allowed`-bronnen, nooit `sensitive`, en
   alleen `kid_safe`-documenten. `chunk` en `transcript_ref` volgen hun document, `embedding` volgt zijn chunk (de
   subquery valt zelf onder het beleid van die tabel).
4. **Sessievariabelen, per transactie** (`set_config(..., true)` = `SET LOCAL`): `search_ai.sub`, `search_ai.roles`
   (komma-lijst, alleen bekende rollen) en `search_ai.kid` (`true`/`false`). Ontbreekt `sub` of heeft `kid` geen
   geldige waarde, dan ziet de rol nul rijen (fail-closed). Een service-token krijgt een lege `sub`.
5. **Zoekroute onder de querierol:** `search.fulltext.search` voert de resultaatquery en de telling van doorzochte
   bronnen uit via `search.rls.as_query_role`: een eigen verbinding (eigen kleine pool) als de querierol, met de
   variabelen en de tijdlimiet als `SET LOCAL`. Omdat de verbinding zelf als de querierol inlogt (`session_user`),
   kan hij niet met `SET ROLE` of `SET SESSION AUTHORIZATION` naar de eigenaar terug. De bestaande `WHERE` blijft
   staan (dubbel slot). De worker, de ingest, het beheer en het bewaren van de zoekgeschiedenis blijven de
   eigenaarsrol gebruiken; de tabellen staan bewust niet op `FORCE`.
6. **Aanmelden:** in de image via de unix-socket (`0700`, alleen uid 568) met `trust`, zonder wachtwoord. Buiten de
   image (een database met wachtwoordcontrole) zet de beheerder een wachtwoord op de rol en
   `SEARCH_AI_QUERY_ROLE_PASSWORD`; de tests doen dat met een synthetische testwaarde.
7. **Weg terug:** `downgrade` naar 0003 haalt het beleid weg, zet RLS uit, trekt de rechten van de rol in en
   verwijdert de rol. Er gaat geen rij verloren (geen `DROP OWNED`; bezit de rol onverwacht iets, dan faalt
   `DROP ROLE` zichtbaar en blijft alles staan).
8. **Vorige image op het nieuwe schema (V-070):** een image zonder migratie 0004 kent revisie `0004` niet; zijn
   migratiestap faalt en de bewaker start de API niet ("databasemigratie mislukt"). De vorige image start dus niet
   ongemerkt op het nieuwe schema. Terugvallen gaat via `search_ai migrate --down 0003` met de nieuwe image of via de
   back-up van vóór de upgrade in `/appdata/backups` (ADR-0008), niet door de oude image op de nieuwe gegevens te
   starten.

## Grenzen
- RLS beschermt tegen een query zonder of met een te ruime `WHERE`. Wie willekeurige SQL op de querierol-verbinding
  kan uitvoeren, kan de sessievariabelen zelf zetten; daartegen beschermen de vaste, geparametriseerde queries. Zo'n
  aanvaller kan nog steeds niet schrijven, geen zoekgeschiedenis of audit lezen en geen beleid uitzetten.
- De querierol kan via `access_scope` en `index_source` zien welke bronnen en ACL-regels bestaan (geen inhoud); die
  tabellen zijn nodig voor het beleid en hebben zelf geen RLS.
- Lokale testclusters houden na `DROP DATABASE` de rol `<database>_query` over; de volgende migratie hergebruikt en
  herstelt hem.

## Tests
`apps/api/tests/integration/test_i14_rls.py`: zonder sessievariabelen nul rijen in alle vier de tabellen; de context
van B ziet zonder `WHERE` geen rij van A; `SET ROLE`/`SET SESSION AUTHORIZATION` naar de eigenaar, beleid uitzetten,
weggooien of toevoegen, `BYPASSRLS`, schrijven en de zoekgeschiedenis lezen worden geweigerd; `row_security = off`
geeft een fout in plaats van alle rijen; een kinderprofiel ziet alleen het kindveilige document; het beleid laat per
gebruiker precies dezelfde documenten door als `acl.document_condition`; de zoekroute houdt de rijen van A tegen ook
als de `WHERE` is weggehaald; op, neer naar 0003 en weer op op een gevulde database laat alle rijen staan.
`deploy/allinone/smoke-test.sh` controleert de rol en RLS na de eerste start en in een nieuwe container op dezelfde
`/appdata`.
