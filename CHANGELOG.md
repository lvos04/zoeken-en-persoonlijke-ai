# Wijzigingen

## Nog niet uitgebracht

## [0.2.0] - 2026-12-10

Versie 2 (P5) van *Zoeken en persoonlijke AI*: zoeken over eigen bronnen met rijbeveiliging, toestemming per bron,
veilige vraag-en-antwoord en de nieuwe optionele vertaalapp `mt`. De afzonderlijke wijzigingen staan hieronder.

- **Zoeken (B07):** bestanden, logs, Immich-metadata en de Jellyfin-bibliotheek (met kinderfilter en ondertitels met
  tijdcode) in één index met PostgreSQL 16 + pgvector.
- **Rijbeveiliging (RLS, ADR-0019):** zoekopdrachten lopen via een aparte queryrol met rijbeveiliging in de database;
  het leesrecht wordt vóór de rangschikking toegepast.
- **Toestemming (B07-001, B07-006):** alleen bronnen met actieve toestemming van de eigenaar worden geïndexeerd;
  intrekken schoont aantoonbaar op (ook na het terugzetten van een back-up), met privacyrapport en export.
- **Veilige vraag-en-antwoord (B07-005, ADR-0022):** alleen via een optionele lokale taalmodel-app, met citaten, zonder
  gereedschap en met afweer van ingesloten opdrachten in bestanden en logs.
- **Vertaalapp `mt` (S-P5-103, B03-044):** nieuwe optionele app (standaard uit) die Nederlandse ondertitels maakt:
  Engels naar Nederlands met OPUS-MT via CTranslate2 int8, **alleen CPU**, zonder GPU en zonder uitgaand verkeer. Het
  model zit in de image en wordt bij elke start op sha256 gecontroleerd. De release publiceert
  `ghcr.io/lvos04/mt:0.2.0` met `mt-digests.json` en `mt-sbom.spdx.json`; installatie volgens `deploy/mt/CUSTOM_APP.md`.
- **Contract 1.4:** de platformcontracten 1.4 zijn bytegelijk overgenomen en de manifestvalidator is gepind op
  appstore-en-fork `6a2a22a` (kent het `model_app`-blok).
- **Release:** tag `v0.2.0` publiceert `ghcr.io/lvos04/zoeken-en-persoonlijke-ai:0.2.0` (`digests.json`,
  `sbom.spdx.json`) en `ghcr.io/lvos04/mt:0.2.0` (`mt-digests.json`, `mt-sbom.spdx.json`). De manifesten pinnen de
  nieuwe digests pas na de release; tot dan blijft het hoofdmanifest op de gepinde release 0.1.1.

- **Ondertitels doorzoeken met tijdcode en herkomst "machinevertaling" (B07-004, Δ-ZK-1, ADR-0023).** Met de scope
  `transcripts.read` leest de Jellyfin-adapter de bestaande externe tekstondertitels van een item
  (`GET /Videos/{id}/{id}/Subtitles/{index}/Stream.json`, alleen lezen; ingebedde en beeldondertitels niet). Een
  zoekresultaat uit een ondertitel geeft "Zoek moment": `tijdcode` (`start_ms`, `eind_ms`), een `deeplink` naar het
  item in de webclient (adres uit de broninstelling) en altijd `herkomst`; een spoor met het token
  `Machinevertaling` heet in elk resultaat "Machinevertaling". Media zonder ondertitel geven een resultaat zonder
  tijdcode. Migratie 0005: `transcript_ref.origin` staat `machine_translation` toe en een fragment met tijdcodes hoort
  altijd bij een transcript van hetzelfde document (database-regels). Spraakherkenning op video is niet gebouwd
  (besluit BG-06 en S-P5-20 nodig). Voor een `.strm` of een video zonder videostroom vraagt de adapter geen
  ondertitel (de server zou dan analyseren en schrijven, V-110). Vraag-en-antwoord toont bij een passage uit een
  ondertitel ook de herkomst en de deeplink.
- **Opschoonbewijs, privacyrapport, export en herstel (B07-006, ADR-0024).** Een opschoonrun legt naast de tellingen
  een controlesom vast van wat er verwijderd is (`counts.controlesom_verwijderd`) en bewijst met
  `verification.controlesom_na` = `controlesom_leeg` dat er niets over is. `GET /search/v1/privacy/report` geeft
  iedere gebruiker een rapport over de eigen bronnen (scopes, afgeleide data, wie leesrecht heeft), zonder inhoud en
  zonder iets van anderen. `GET /search/v1/export/settings` (beheerder) exporteert bronnen, toestemming, leesrechten
  en bewaartermijnen als versieerbaar JSON-bestand, zonder sleutels en zonder index (die is herbouwbaar). De
  back-upmap `/appdata/backups` staat op 0700 en dumps op 0600. Na het terugzetten van een databasekopie geeft
  herindexeren dezelfde documentset zonder dubbele fragmenten. Een ingetrokken bron komt na zo'n herstel niet terug:
  de intrekking staat ook in `/appdata/secrets/ingetrokken-bronnen.json` en wordt bij de start, vóór elk zoekverzoek
  en vóór elke indexeerronde opnieuw toegepast. Op een dataset die het back-upbestand niet op 0600 laat zetten
  (NFSv4-ACL) maakt de app geen back-up en meldt dat met een herstelstap. De modelwissel volgt met S-P5-14 (BG-06).
- **Vraag-en-antwoord met citaten (B07-005, ADR-0022).** `GET /search/v1/answer?q=…` geeft de passages die je mag
  zien (zelfde leesrecht en kinderfilter als zoeken) met bron, fragment, relevantie en een maat voor onzekerheid. Een
  antwoord komt alleen van een optionele lokale taalmodel-app op het eigen netwerk (`SEARCH_AI_LOCAL_LLM_URL`,
  standaard leeg = uit); zonder app is het antwoord `capability_unavailable`, een extern adres wordt geweigerd en
  externe verwerking geeft `501`. Tekst uit bestanden en logs wordt nooit een opdracht: passages met opdrachttaal
  worden gemarkeerd en niet aan het model gegeven, het model krijgt geen gereedschap, en een citaat naar een niet
  opgehaalde passage wordt verwijderd. Vraag en antwoord worden niet bewaard.
- **Jellyfin/Jelly Leon indexeren met kinderfilter (B07-002, EX36, ADR-0021).** De Jellyfin-adapter leest via
  `GET /Items` (Jelly Leon 12.4) alleen titels, overzichten, genres, tags, jaar en leeftijdskeuring van films, series,
  afleveringen en video's; nooit kijkstatus (`enableUserData=false`, geen `userId`), paden, mediastromen, personen of
  afbeeldingen, en nooit een schrijvend verzoek. Gebruik een API-sleutel van de server (Dashboard → API-sleutels; een
  sessietoken laat de server de apparaatactiviteit bijwerken), ingesteld met `PUT /search/v1/sources/{id}/api-key`;
  de adapter stuurt hem alleen als `Authorization: MediaBrowser Token="…"`. Kinderprofielen vinden alleen items met
  een keuring tot en met 6 jaar (bv. `AL`, `NL-6`, `G`, `TV-Y`); zonder of met een onbekende keuring is een item niet
  kindveilig. Een aflevering is alleen kindveilig als ook haar seizoen en serie een veilige keuring hebben.
- **Indexeren van bestanden (B07-002, ADR-0018).** `POST /search/v1/reindex` zet voor een bestandsbron met actieve
  toestemming een run in de wachtrij (`202`; een lopende run wordt teruggegeven). De worker leest in kleine,
  hervatbare batches alleen tekstbestanden binnen de gekozen mappen, slaat binaire, te grote en via een symlink
  bereikte bestanden over met een reden, haalt geheimen uit de tekst vóór het indexeren en controleert per batch of
  de toestemming er nog is (anders stoppen en opschonen). Ongewijzigde bestanden worden niet opnieuw gelezen,
  verdwenen bestanden verdwijnen uit de index; de originelen worden nooit gewijzigd. Indexstatus met de laatste run,
  tellers en (alleen voor de eigenaar) de overgeslagen bestanden: `GET /search/v1/sources/{id}/runs`.
- **Immich (alleen metadata) en logbestanden indexeren (B07-002, EX43, ADR-0020).** De Immich-adapter leest via de
  Immich-API (v3.3 en v3.4) alleen namen, beschrijvingen, datums en plaatsen van albums en eigen foto's en video's;
  nooit beeldbytes, gezichten, personen, GPS of paden. Privé-albums en foto's vindt alleen de eigenaar; een album dat
  de eigenaar in Immich deelt, vindt de hele toegangslijst. De API-sleutel stel je in met
  `PUT /search/v1/sources/{id}/api-key`; hij staat versleuteld in de kluis, wordt nooit teruggegeven (alleen de
  laatste 4 tekens) en verdwijnt bij intrekken. Bij een geweigerde sleutel, een time-out, een niet-ondersteunde versie
  of een lange `Retry-After` mislukt de run met een leesbare reden zonder iets te verwijderen; bij 429 wacht de
  adapter nooit korter dan `Retry-After`. Miniaturen staan niet in de index: `GET /search/v1/documents/{id}/thumbnail`
  geeft `501` (de Hub toont ze via Immich). Logbestanden gaan via de bestandenadapter, met fragmenten per hele regel
  en verplichte, voor logs ruimere redactie van geheimen (ook kale tokens, `?key=`, sessiecookies); een logregel
  wordt alleen als tekst opgeslagen. Jellyfin geeft nog `501`.

## 0.1.1 — 2026-11-26

- **Koppelen op een TrueNAS-dataset met preset Apps.** Op een dataset met NFSv4-ACL negeert ZFS de rechten `0600` van
  een nieuw bestand; de dienst las zijn net geschreven `hub-link.json` daarna als onleesbaar terug en bleef op
  *Koppelstatus onleesbaar* staan (met een env-token zelfs in een lus van vervangen). Nu zet hij `0600` na het
  aanmaken (`fchmod`) en accepteert hij ruimere rechten alleen als het bestand een NFSv4-ACL draagt; een symlink, een
  andere eigenaar en schrijfrechten voor iedereen blijven onleesbaar. Hetzelfde geldt voor `vault.key` en
  `identity.ed25519`; een geweigerde `chmod` laat de start niet crashen.
- Een nieuw koppelbestand dat de dienst niet zou kunnen teruglezen, vervangt het huidige nooit: de vorige toestand
  blijft staan, er gaat niets naar de Hub en de statuspagina meldt `koppelbestand_niet_opgeslagen` (503).
- Het manifest en de installatiehandleiding gebruiken `ghcr.io/lvos04/zoeken-en-persoonlijke-ai:0.1.1` met digest
  `sha256:3c385eed778a0d09bdfab1f42ff4b9bca0bd0a4edf885f98f9789ea33f347892`, op 2026-11-27 anoniem gecontroleerd op GHCR.

## 0.1.0 — uitgebracht 2026-11-26

Eerste versie van de dienst *Zoeken en persoonlijke AI* (TrueNAS Home Platform V2).

- **Release (S-P6-06):** tag `v0.1.0`, image `ghcr.io/lvos04/zoeken-en-persoonlijke-ai:0.1.0` met digest
  `sha256:ad8aa1c9f08ece5b9a6873d426a94c7a01bb517024fb433afc3ec716bea9d067` (bijlage `digests.json`). Het manifest
  pint die digest; de geaccepteerde bevinding `digest_pending_release` is vervallen. Installatie op een echte NAS:
  NIET GEVALIDEERD.

- **Manifestvalidator (KLEIN-104):** CI gebruikt nu de vaste commit
  `a994c2a51f45b81b2c48c6533b0ccf51ba857f5a` van `appstore-en-fork` (ADR-0023, C1.3-ASF-15): `accounts`, de
  uitgebreide accountnamenlijst, variant B, `vault_ref_not_allowed` ook in validate en de extra checklistwaarde.
  Het eigen manifest blijft ongewijzigd: vóór en na exit 0 met alleen de geaccepteerde `digest_pending_release`;
  alleen de schemahash verandert. Zie `docs/TESTRAPPORT.md`; de bewijsstatus blijft gelijk.

- **Dienstkern:** FastAPI + SQLAlchemy 2 + Alembic op een ingebouwde PostgreSQL 16 met pgvector 0.8.7; authenticatie
  met Hub-JWT (JWKS, gecachet, fail-closed) en service-token; koppelen met eenmalig enrollment-token of koppelcode;
  foutformaat met trace-id; Idempotency-Key; healthz/readyz; connectorcontract; outbox naar de Hub; NL-statuspagina.
- **B07-001 Bronselectie en toestemming:** lees-padenallowlist (leeswortels, paden per bron, vaste uitsluitingen,
  geen symlinks naar buiten), consent-register met scopes gebonden aan een momentopname, toestemming alleen door de
  gegevenseigenaar, gebruikers-ACL vóór ranking, kinderprofiel-beperkingen, intrekken met gecontroleerde purge van
  index en embeddings (originelen ongemoeid).
- **Datamodel B07 en B15** als migratie 0001 (logica van B07-002…006 en B15 volgt in P5).
- **Installatie:** één alles-in-één image als standaard TrueNAS Custom App (`deploy/truenas/CUSTOM_APP.md`), manifest
  v1, CI met rooktest van de image, release met SBOM en digest.

- **Review P0 (onafhankelijk):** migratie 0002 met samengestelde bron-sleutels (chunk/transcript/embedding kunnen
  niet aan een andere bron hangen dan hun ouder); vectorzoeker met gebruikers-ACL vóór de afstands-ranking (intern en
  getest, ook met HNSW; de API voor semantisch zoeken blijft 501); intrekken wist ook bewaarde zoekgeschiedenis en
  trekt spraakcontext op de bron in; de back-up vóór een upgrade bevat geen indexinhoud, zoekgeschiedenis of
  transcripten meer; verzoeklimiet (429) en tijdlimiet (503) op zoeken; database-socket alleen voor 568; rooktest
  toetst pgvector echt en databehoud na herstart, harde kill en nieuwe container (ADR-0008).
- **P0 afmaken (CI groen, ADR-0009):** de rooktest bekijkt `/appdata/secrets` (bewust `0700/568`) via een
  alleen-lezen wegwerpcontainer in plaats van als host-gebruiker, zodat hij ook op de niet-root GitHub-runner werkt;
  testmappen zijn deterministisch van root; de bewaker geeft een duidelijke Nederlandse fout als de app als andere
  gebruiker dan root of 568 start (*Custom User*), in plaats van een Engelse `initdb`-melding.

- **QA P0-afronding (ADR-0010):** een bronpad dat onder de leeswortel via een symlink loopt, wordt geweigerd en nooit
  gelezen (kon een niet-geselecteerde share openen); vervaldatum zonder tijdzone → 422 i.p.v. 500; geen lege namen
  of eigenaar; cursor alleen een geheel getal ≥ 0; connector-health `unknown` (niet `healthy`) zolang de
  Hub-sleutels onbekend zijn; kinderprofiel nooit de beheerweergave; de image zet zelf no-new-privileges (het
  TrueNAS-formulier kan dat niet) en de rooktest start zonder die vlag.

- **Platformcontract 1.2 (ADR-0011):** koppeling in `/appdata/secrets/hub-link.json` (0600, atomair, `flock`) in
  plaats van de vault in de database, met eenmalige overzetting; enroll exact volgens §3.3 met volledige
  antwoordcontrole, sleutelset-vingerafdruk (`HUB_KEY_FINGERPRINT` of op de statuspagina) en bevestiging met
  `services/self`; herhaling na een herstart, `429` met `Retry-After`, nooit redirects volgen; gepinde Hub-sleutels
  (geen JWKS-cache meer) met ondertekende sleutelrotatie; de Hub meldt zich met een dienst-JWT (`token_use:
  hub_service`), het eigen service-token wordt inkomend geweigerd; vaste `reason`-waarden; `jti` verplicht met een
  persistente replaycache (migratie 0003); intrekking pas na 401 op `services/self`; tokenrotatie op verzoek van de
  Hub; `GET /connector/v1/hub-link` + `POST /connector/v1/hub-link/unlink` vervangen `/search/v1/enrollment*`;
  statuspagina koppelt alleen zolang nooit gekoppeld (met vingerafdruk, 5 per 15 min per bron-IP), geen lokale
  ontkoppelcode meer; bodygrens telt ook chunked verzoeken (`413`, `details.max_bytes`); geen root-PID 1 meer
  (`dumb-init` weg, de bewaker is PID 1 en ruimt zombies op), rooktest controleert elk proces; manifest volgens §9;
  Custom App-instructie met tag + digest en registry-login alleen als terugval.

- **QA contract 1.2 (ADR-0012):** zonder geldige authenticatie altijd 401, ook bij een onleesbare JSON-body (was
  422/400); hooguit één koppelpoging tegelijk via de statuspagina, en een koppelcode vervangt nooit een koppeling die er
  intussen is; de bewaker volgt als root nooit een symbolische koppeling (in `/appdata` → duidelijke fout; socketmap in
  `/tmp` → opnieuw aangemaakt), zodat een 568-proces root niet buiten `/appdata` kan laten chownen; extra negatieve
  tests (verlopen/hergebruikt token, `X-Forwarded-For`, gewisselde Hub-sleutel, koppelen na intrekking) en rooktest
  secties 7/7b; na een 413 wordt de rest van de body begrensd weggelezen (4 MiB, 2 s), zodat de client de 413 krijgt in
  plaats van een verbindingsreset; interoptest tegen de echte Hub (`tests/interop`, alleen lokaal).

- **Statuspagina in Peil (ZA9, ADR-0013):** `GET /` rendert het framework-vrije statuspagina-sjabloon van de
  ontwerptaal Peil 1.1.0 als versie-gepinde kopie met herkomstkop (`design/ontwerptaal/`, O-14); de dienst en de
  image-bouw controleren de sha256, CI faalt bij drift met de bron in `ai-server-manager`. Geen JavaScript, CSP
  `default-src 'none'`. Koppelformulier alleen zolang nooit gekoppeld, met verplicht vingerafdrukveld (veldnamen van het
  sjabloon: `hub_adres`, `koppelcode`, `hub_vingerafdruk`); geen ontkoppelen of ontkoppelcode. Foutmelding met vaste
  code en de Trace-ID van die poging (selecteerbaar; niet uit de URL), veldfout met `aria-invalid`. Eerste signaal
  nooit groen als de dienst niet gereed of niet gekoppeld is; *Alles gezond* alleen als ook de connector-gezondheid
  gezond is. Browsercontrole (axe-core 0 overtredingen, geen overloop op 320 px, geen CSP-schending) in een eigen
  CI-job en schermafdrukken in `docs/screenshots/peil/statuspagina/`.
- **Ontwerpreview statuspagina (ADR-0014, `docs/ontwerp/PEIL_REVIEW.md`):** review door de design-agent tegen de echte
  dienst. Doorgelopen zijn 12 toestanden × 320/360/390/768/1440 × licht/donker, bereikt via het formulier en via
  Hub-acties in de simulator. Uitkomst: 0 axe-overtredingen, tekst ≥ 7:1, geen overloop.
  - Hersteld (alleen tekst en weergave):
    - geen taak-ID's (B07/B15) en geen "in orde" meer op de pagina;
    - "Gekoppelde shares" met "Niet ingesteld" in plaats van "Leeswortels"/"Geen";
    - *Gereed* noemt per toestand de echte reden;
    - "Alles gezond" telt de functies die nog niet beschikbaar zijn;
    - de melding `hub_weigerde` noemt alleen de koppelcode, en een fout staat niet meer drie keer op de pagina;
    - meldingen volgen wat, waarom en wat je kunt doen;
    - de paginatitel herhaalt niets;
    - de noodpagina zonder sjabloon heeft systeemkleuren (licht en donker), ≥ 14 px en een selecteerbare Trace-ID;
    - geen code zonder breekpunt meer in de melding; die liep bij ruimere tekstafstand buiten het vak (gevonden door
      CI).
  - Nieuw: `tests/ui/peilcontrole.mjs` toetst contrast in de DOM, 44 px, focus, vaste woorden en "nooit groen";
    `make ui-echt` en een CI-stap draaien de review tegen de echte dienst.
- **QA statuspagina (ADR-0015):** onafhankelijke controle na ZA9 en de ontwerpreview. Alle CI-stappen waren groen;
  zeven bevindingen in code en documenten zijn hersteld.
  - Een foutmelding verschijnt alleen bij een echte poging van het afgelopen kwartier (geldige poging-sleutel). Een
    zelfgemaakte link toont niets meer, dus ook geen *al eens gekoppeld* naast het formulier.
  - Een formulier-POST met `Sec-Fetch-Site` anders dan `same-origin` wordt geweigerd. Zo kan een andere app op
    hetzelfde NAS-adres niet posten (zelfde site, `Origin: null`).
  - De invoer wordt als geheel gecontroleerd en nooit eerst afgekapt (koppelcode > 32 tekens is ongeldig).
  - Een poging op een onleesbaar koppelbestand krijgt een eigen melding met code en Trace-ID en gaat niet naar de Hub.
  - De toelichting bij *Niet gereed* volgt de toon van de pil.
  - Code en Trace-ID van elke poging staan in de app-log.
  - `CUSTOM_APP.md` noemt de echte meldingen.
  - `EVIDENCE.json`: `validatie` is altijd een lijstwaarde (A4); de bewakende test controleert per Excel-blad.
  - Acht punten in het Peil-sjabloon zelf gaan als voorstel naar `ai-server-manager`.

- **Contract 1.3 en Peil 1.1.1 (ADR-0016):** alle punten die de conformiteitslijst voor deze repo als NU markeert
  (C1.3-ZPA-01 … -12); -13 (manifest) wacht op de validator van appstore-en-fork, -14 hoort bij P5 (bijgewerkt:
  -13 is gebouwd in de QA-ronde hieronder).
  - Kopieën van `PLATFORM_CONTRACTEN.md` 1.3 en `CONTRACT_1.3_CONFORMITEIT.md` met drifttest (bron `0a7143b`).
  - Statuspagina: `Referrer-Policy: same-origin`; exacte `Origin` (`null` → 403), `Sec-Fetch-Site`, `Host`-beperking
    tegen DNS-rebinding (403 `host_niet_toegestaan`). De POST krijgt direct de pagina met de melding en de echte
    HTTP-status (409 `koppelen_bezig`/`al_gekoppeld`, 422 bij foute invoer, 429 bij te veel pogingen); elke POST na de
    herkomstcontrole telt als poging; precies één logregel per poging. *Gereed* vraagt de bevestiging door de Hub.
  - Peil 1.1.1: renderer in één doorgang, nieuwe tonen (niet-gekoppeld, nog-niet, verouderd, gate), meldingsrol,
    onleesbaar-blok, koppelen bezig, totaalregel E10; controles ook op 1024 px en met DejaVu Sans.
  - Koppelbestand 1.3: schema 1.3, verkeerde eigenaar of rechten = onleesbaar, vervangen alleen bij de eerste
    schrijfactie van een poging met een nieuw env-token (origineel bewaard), vaste codes van 1.3, `rotation_sequence`.
  - Adressen: alleen canonieke IP-vormen; `base_url` alleen als hij geldig is; verboden bereiken ook na
    DNS-resolutie bij elke verbinding.
  - JWT: `aud` precies één string, geen `kid` = `unknown_key`, elke mutatie verbruikt de `jti`.
  - Sleutels: vingerafdruk over alle policy-sleutels (testvector `HN69-2PHK-XV2D-X85W`).
  - Events: vaste `service.*`-namen en -entiteit, alleen eigen domeinen, inboxgrenzen vóór verzending.
  - Connector: vaste checknamen (`database`, `worker`, `jobs`, `hub_link`), hartslag van de worker, totaal =
    slechtste check, `limits.max_age_s`, `meting_verouderd`.
  - API: foutcatalogus (o.a. 422 `idempotency_key_reused`) en een statische Idempotency-Key-test.
  - Image: bounding set leeg bij een start als root; healthcheck met controlevlag; rooktest controleert het apart.

- **QA contract 1.3 (onafhankelijke review, ADR-0017):**
  - **C1.3-ZPA-13 gebouwd:** de validator van appstore-en-fork is klaar (C1.3-ASF-08). Het manifest heeft nu:
    - de kop 1.3;
    - een monitorplan op `/readyz`;
    - licentie GPL-3.0;
    - `digest_pending_release` met reden in `accepted_findings`.

    CI valideert het met `--strict` (validator op een vaste commit). Negatief getoetst: `HUB_URL` in de env geeft
    `reserved_env`.
  - **Retry-After (§5):** na een 429/503 met `Retry-After` gaat er nooit eerder iets naar de Hub. Dat geldt voor de
    Hub-client, voor koppelen (503), voor de sleutelpoll en voor de outbox (de ronde stopt).
  - **Outbox (§7, RV12):** een 401 die een intrekking blijkt, telt geen poging.
  - **Sleutelrotatie-events (§7):** `service.key_rotation.applied` komt er ook als de achtergrondpoll van de API de
    rotatie toepast. `service.key_rotation.rejected` komt één keer per geblokkeerde reeks.
  - **Image:** `SEARCH_AI_UID`/`SEARCH_AI_GID` = 0 wordt geweigerd, zodat nooit alles als root blijft draaien.
  - **Interop:** de test tegen de echte Hub-code (contract 1.3) controleert ook schema 1.3, `rotation_sequence` en de
    `service.*`-events in de inbox van de Hub.
- **Databasefouten (V-094):** de engines van de dienst en van de migraties staan op `hide_parameters`, zodat een
  databasefout geen parameterwaarden (mogelijk geheimen) meer in de foutmelding of de log zet.
- **Databasefouten (KLEIN-35):** de algemene foutafhandeling van API en worker logt alleen soort, sqlstate, constraint en tabel; een logfilter haalt de DETAIL-regel van PostgreSQL (sleutelwaarde of rij) ook elders uit de log.

Niet gebouwd (eerlijk `capability_unavailable`): ingest (B07-002), semantisch/hybride zoeken (B07-003),
mediamomenten (B07-004), vraag-en-antwoord (B07-005), opschoonrapport/export (B07-006), alle spraakfuncties (B15).
Validatie op een echte NAS: **NIET GEVALIDEERD**.
