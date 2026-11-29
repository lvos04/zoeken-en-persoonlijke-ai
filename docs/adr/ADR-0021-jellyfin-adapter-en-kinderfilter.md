# ADR-0021 — Ingest: Jellyfin/Jelly Leon-adapter (alleen bibliotheekmetadata) en kinderfilter per item

Status: aanvaard · Datum: 2026-11-29 · Fase: P5 (stap S-P5-12) · Excel: B07-002, EX36
Bouwt voort op: ADR-0003 (scopes per bronsoort, kinderprofiel), ADR-0018 (adapterlaag), ADR-0019 (rijbeveiliging),
ADR-0020 (sleutel in de kluis, adresregels, foutcodes), contract §1 (de fork heet zichtbaar "Jelly Leon", technisch
blijft de API "Jellyfin").

## Context
`jellyfin` stond in `SOURCE_KINDS`, maar herindexeren gaf `501 capability_unavailable`. B07 vraagt titels,
overzichten, genres, tags en de leeftijdskeuring als metadata; EX36 eist dat een kinderprofiel geen geblokkeerde titel
vindt. Tot nu toe kreeg elk document `kid_safe = kid_allowed` van de bron: een film voor 16+ in een bron die voor
kinderen openstaat, was dan vindbaar voor een kind.

## Bron en versie van de API
- Vastgelegde OpenAPI van Jelly Leon `12.4.0` (`jelly-leon/docs/openapi/jelly-leon.openapi.json`, `info.version`
  `12.4.0`, gelezen 2026-11-29). Gebruikte routes (en niets anders):

  | Route | Sleutel | Gebruik |
  |---|---|---|
  | `GET /System/Info/Public` | nee (openbaar) | versiecontrole (`Version`) |
  | `GET /Items` | ja | `recursive=true`, `includeItemTypes=Movie,Series,Episode,MusicVideo,Video`, `fields=Overview,Genres,Tags,CustomRating`, `enableUserData=false`, `enableImages=false`, `sortBy=DateCreated,SortName`, `startIndex`/`limit` (500) |

- Ondersteund is `major.minor` 12.4 (`jellyfin.SUPPORTED`); elke andere versie geeft `versie_niet_ondersteund` en er
  wordt niets gelezen of verwijderd.
- Sleutel alleen in `Authorization: MediaBrowser Token="<sleutel>"`. In 12.x zet de migratie
  `DisableLegacyAuthorization` `EnableLegacyAuthorization` uit; dan leest de server `X-Emby-Token`,
  `X-MediaBrowser-Token` en `api_key` niet meer (`Jellyfin.Server.Implementations/Security/AuthorizationContext.cs`).
  Emby als bron valt buiten deze stap (andere authenticatie, geen eigen bronsoort).

## Besluit
1. **Alleen lezen, ook aan de serverkant (V-110).** De adapter doet uitsluitend `GET` op de twee routes. Met een
   **API-sleutel van de server** (Dashboard → API-sleutels) is de aanroeper geen gebruiker: `GetItems` geeft dan geen
   gebruikersgegevens (`ItemsController.GetItems`: "if api key is used … `user` will be null") en
   `AuthorizationContext` schrijft niets bij. Met een apparaat-/sessietoken zou de server `DateLastActivity` van dat
   apparaat bijwerken; gebruik daarom een API-sleutel (ook vermeld in de CHANGELOG). Nooit gebruikt: `userId`, `UserData`,
   afspeelinformatie (`PlaybackInfo`, streams), `MediaSources`, `MediaStreams`, `Path`, `People`, afbeeldingen en elke
   schrijvende route. De kijkgeschiedenis wordt niet gelezen en niet geraakt (HARDE EIS).
2. **Witte lijst:** `Id`, `Name`, `Type`, `SeriesId`, `SeasonId`, `SeriesName`, `ProductionYear`, `Overview`, `Genres`, `Tags`
   (elk hooguit 30), `OfficialRating`, `CustomRating` en `DateCreated`. Al het andere in een antwoord wordt genegeerd.
   Documentsleutel `item/<Id>`, `visibility='source'` (de toegangslijst van de bron bepaalt wie zoekt). De keuring
   staat ook in de tekst ("Leeftijd: NL-12" of "Leeftijd: geen keuring").
3. **Leeftijdskeuring → kinderfilter.** `Document.kid_safe` (nieuw veld, standaard `True` zodat bestanden, Immich en
   logs niet veranderen); de runner zet `document_ref.kid_safe = bron.kid_allowed AND item.kid_safe`. Een item is
   kindveilig alleen als elke aanwezige keuring (`OfficialRating`, en `CustomRating` als die er is) in
   `KID_SAFE_RATINGS` staat: de teksten met score ≤ 6 in elk ratingsysteem van Jellyfin waarin ze voorkomen
   (`Emby.Server.Implementations/Localization/Ratings/*.json`; dezelfde grens als JLT-11, `MaxParentalRating` 6).
   De lijst is een bewust veilige deelverzameling, geen volledige vertaling: wat er niet in staat, telt als niet
   kindveilig.
   Een landvoorvoegsel (`NL-6`, `US:G`, `DE-FSK-6`) en "Rated " tellen mee. Geen keuring, `NR`, `Unrated`, een onbekende
   tekst of een lijst (`G/PG`) = **niet** kindveilig. **Aflevering (R-VEILIG-1):** kindveilig alleen als elke aanwezige
   keuring van de aflevering, haar seizoen én haar serie (officieel en eigen) veilig is; een TV-G-aflevering in een
   serie met `CustomRating` 16 is dus niet kindveilig. Seizoenen worden daarvoor mee gelezen (`includeItemTypes`
   met `Season`, zelfde `GET` met `enableUserData=false`) maar niet geïndexeerd. Ontbreekt de serie of het seizoen
   in de run, of heeft de serie geen keuring, dan is de aflevering niet kindveilig; een seizoen zonder eigen keuring
   erft die van de serie (zoals Jellyfin dat doet). Wordt een keuring strenger, dan geldt dat bij de volgende run (de ETag omvat
   `kid_safe` en de runner vergelijkt `kid_safe` ook bij gelijke tekst).
4. **Waar het filter werkt:** ongewijzigd `acl.document_condition` (`DocumentRef.kid_safe` in de `WHERE` vóór
   `ts_rank`, `ORDER BY` en `LIMIT`, ADR-0003 punt 5) en het RLS-beleid van migratie 0004 (`kid_safe AND
   classification <> 'sensitive'`, ADR-0019). De vectorroute (`semantic.py`) gebruikt dezelfde voorwaarde (V-055);
   S-P5-14 moet die behouden. Geen migratie: `document_ref.kid_safe` bestond al.
5. **Volledigheid:** alle pagina's worden gelezen vóór de eerste batch. Verandert `TotalRecordCount` tijdens het lezen,
   komt er een lege pagina vóór het totaal, of zijn er meer items dan `ingest_max_files`, dan is de run niet volledig en wordt niets als "verdwenen" verwijderd
   (`verwijderen_overgeslagen`); de volgende volledige run ruimt op.
6. **Sleutel, adres en fouten** zoals ADR-0020: `PUT /search/v1/sources/{id}/api-key` (kluis, alleen `last4`),
   adrescontrole bij aanmaken én vlak voor verbinden via `HubClient`, foutcodes `geen_sleutel`, `adres_ongeldig`,
   `sleutel_geweigerd` (401), `sleutel_mist_recht` (403), `bron_overbelast`, `bron_te_traag`, `bron_niet_bereikbaar`,
   `bron_fout`, `antwoord_onleesbaar`, `versie_niet_ondersteund`. De log noemt alleen de bron-ID en de code.
7. **Scope:** `metadata.read` (`text_scope`). Zonder die scope wordt niets opgeslagen. Ondertitels
   (`transcripts.read`) volgen in S-P5-16.

## Grenzen (bewust)
- Een API-sleutel ziet alle bibliotheken van de server; per-gebruiker-bibliotheekrechten van Jellyfin worden niet
  overgenomen. Wie wat vindt, bepaalt de toegangslijst van de bron.
- Muziek, boeken en foto's uit Jellyfin worden niet geïndexeerd (alleen de vijf videotypes).
- Per run staat de metadata van de hele bibliotheek in het geheugen (begrensd door `ingest_max_files`), zoals bij
  Immich.
- De simulator volgt de vastgelegde OpenAPI en het broncodegedrag (V-073). Gedrag van een echte Jelly Leon- of
  Emby-server met de bibliotheek van de gebruiker is NIET GEVALIDEERD.

## Gevolgen
- `POST /search/v1/reindex` geeft nu ook voor `jellyfin` `202`; de zoekroute meldt
  `ingest: beschikbaar voor files, immich, jellyfin, logs`.
- Geen nieuwe route, geen schemawijziging en geen migratie.
