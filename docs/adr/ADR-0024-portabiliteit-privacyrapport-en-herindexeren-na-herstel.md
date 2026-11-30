# ADR-0024 — Portabiliteit, privacyrapport en herindexeren na herstel

Status: aanvaard · Datum: 2026-11-29 · Fase: P5 (stap S-P5-19) · Excel: B07-006, I14-14-04, I25-25-06, EX44
Bouwt voort op: ADR-0005 (intrekken = opschonen, punt 6), ADR-0008 (back-up zonder indexinhoud), ADR-0018 (ingest).

## Context
B07-006 vraagt een opschoonbewijs met controlesom, een privacyrapport, export en "re-index na restore geeft dezelfde
documentset, geen dubbele chunks". De image maakt al een databasekopie: `pg_dump -Fc` vóór openstaande migraties naar
`/appdata/backups` (nieuwste 3), zonder de inhoud van de afgeleide index, zoekgeschiedenis en transcripten
(`migrations.BACKUP_SCHEMA_ONLY_TABLES`). Die map stond op de standaardrechten (0755, dumps 0644: V-085).
BG-06 staat op "voorlopig geen embeddings"; de modelwissel (bouwpunt 4, hangt aan S-P5-14) is daarom niet gebouwd.

## Besluit
1. **Opschoonbewijs met controlesom.** `service.derived_checksum` is een SHA-256 over de gesorteerde sleutels van alle
   afgeleide rijen van een bron (id plus inhoudshash of modelnaam, nooit tekst). `purge_source` legt in de run vast:
   `counts.verwijderd` (tellingen vóór), `counts.controlesom_verwijderd` (controlesom vóór), en in `verification`
   `na_verwijderen` (tellingen na), `controlesom_na` en `controlesom_leeg` (SHA-256 van niets). De run slaagt alleen
   als alle tellingen 0 zijn, de zoekgeschiedenis weg is en `controlesom_na == controlesom_leeg`. Geldt voor
   intrekken, verlopen toestemming, de nacontrole van de worker en `DELETE /search/v1/sources/{id}/index`.
2. **Privacyrapport** `GET /search/v1/privacy/report`: alleen over de ingelogde gebruiker zelf (`owner_sub` = `sub`),
   ook voor een beheerder (het overzicht van alle bronnen blijft `GET /search/v1/privacy/coverage`). Per eigen bron:
   status, toestemming (sinds/tot), scopes, aantallen afgeleide data en wie leesrecht heeft; daarnaast het aantal eigen
   bewaarde zoekopdrachten en de bewaartermijn. Nooit tekst, bestandspaden of iets van een andere eigenaar.
   Kinderprofiel: 403.
3. **Export van de instellingen** `GET /search/v1/export/settings` (alleen beheerder; `Content-Disposition:
   attachment`, `Cache-Control: no-store`): formaat `zoeken-en-persoonlijke-ai.instellingen`, versie 1. Bevat bronnen
   (soort, naam, eigenaar, status, classificatie, mappen, uitsluitingen, adres), toestemming (scopes, tekstversie,
   momentopname-hash, tijden), actieve scopes, leesrechten en bewaartermijnen. Bevat niet: API-sleutels (alleen
   `api_sleutel_ingesteld`), kluis, Hub-koppeling, audit en de index (herbouwbaar). Deterministisch gesorteerd en
   zonder exporttijd, zodat dezelfde stand dezelfde bytes geeft (versieerbaar). Terugzetten van een export (import) is
   niet gebouwd.
4. **Back-up (I14-14-04).** `migrations.dump_database` maakt de map 0700 en het bestand vooraf 0600 aan (ook met een
   ruime umask; `O_NOFOLLOW`, en daarna `owner_only` omdat een NFSv4-ACL-dataset de 0600 van `open()` negeert),
   pg_dump schrijft daarin; mislukt de dump, dan blijft er geen bestand achter. Blijft het bestand niet 0600 van de
   eigen gebruiker, dan wordt het verwijderd en is er **geen** back-up, met een foutregel en herstelstap in de log
   (review R-VEILIG-1); de migratie gaat door. De procesbewaker zet
   `/appdata/backups` bij elke start op 0700 (lukt dat niet: waarschuwing, geen stop). De rooktest controleert
   `700 568`. Versleuteling van de dump ("DB export encrypted") is niet gebouwd: de dump staat op de dataset van de
   app; de bescherming is de map 0700/568 en de ZFS-rechten van de NAS.
5. **Herindexeren na herstel.** Na het terugzetten van een databasekopie (een volledige kopie met index, of de
   back-up van de app zonder indexinhoud) geeft een volledige herindexering de documentset die de bron nu heeft, een
   tweede herindexering maakt niets nieuws, en er zijn geen dubbele fragmenten. De ingest (ADR-0018) vergelijkt per
   document op sleutel en inhoud; daarvoor was geen codewijziging nodig, alleen het bewijs.
6. **Intrekking overleeft een herstel (review R-VEILIG-2).** `service.revoke` legt elke intrekking ook vast in
   `<data>/secrets/ingetrokken-bronnen.json` (atomair, 0600, `O_NOFOLLOW`, eigenaarcontrole zoals `hub-link.json`).
   `revocations.apply` trekt elke bron uit dat bestand die in de database niet `revoked` is opnieuw in en schoont hem
   op: bij de start van de API, als afhankelijkheid van elke route op `/search/v1` en `/voice/v1`, en in de worker
   vóór elke indexeerronde. Een onleesbaar bestand is fail-closed (503 `intrekkingen_onleesbaar`, worker indexeert
   niet). Lukt het vastleggen niet, dan gaat de intrekking in de database toch door, met een foutregel en
   `buiten_database_vastgelegd: false` in het auditspoor. Gekozen boven een controle tegen de Hub: werkt ook zonder
   Hub-verbinding. Grens: een terugrol van de hele dataset `/appdata` zet ook dit bestand terug.
7. **Modelwissel (bouwpunt 4): niet gebouwd** — geblokkeerd door BG-06 / S-P5-14 (geen embeddings).

## Gevolgen
- Het bewijs van een opschoonrun is met één vergelijking te controleren en zegt welke verzameling er vóór stond,
  zonder inhoud.
- Herstel op de NAS uit een ZFS-snapshot en een herstel met de echte image zijn niet beproefd: NIET GEVALIDEERD.
