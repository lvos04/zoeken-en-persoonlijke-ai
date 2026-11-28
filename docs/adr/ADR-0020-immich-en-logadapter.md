# ADR-0020 — Ingest: Immich-adapter (alleen metadata) en logadapter

Status: aanvaard · Datum: 2026-11-28 · Fase: P5 (stap S-P5-11) · Excel: B07-002, I25-25-01, EX43
Bouwt voort op: ADR-0003 (toestemming, scopes per bronsoort, `visibility='owner'`), ADR-0018 (adapterlaag en
batches), contract §3.2 (adresregels) en §3.10 (credentials van andere apps).

## Context
ADR-0018 bouwde de adapterlaag met alleen de bestandenadapter; `immich` en `logs` gaven `501 capability_unavailable`.
B07 vraagt Immich-metadata en logs als opt-in bron, met dezelfde ACL en zonder gezichtsdata of foto's (ADR-0003
punt 4); EX43 eist dat een kijker een privé-album van een ander niet vindt en dat er geen miniatuur lekt.

## Bron en versie van de Immich-API
- Het platform noemt Immich **v3.3.6** als bronstand (`jelly-leon-platform`
  `install/checklists/I15_IMMICH.checklist.yaml`, commit `587f549f46f1cd1822a06e16dcccecef04ea4565`; daar uitdrukkelijk
  "geen gemeten installatieversie"). De versie op de NAS is niet gemeten.
- Upstream-beschrijving: `open-api/immich-openapi-specs.json` op tag `v3.3.6` (sha256
  `b7f2a9c2543472a9b3a2f32ece82f56cb4b5660d6745d05f2d7903dfb5ba974b`, opgehaald 2026-11-28 van
  `raw.githubusercontent.com/immich-app/immich`). Vergeleken met dezelfde file op tag `v3.4.2` (nieuwste release op
  die dag, sha256 `b5e0f4cfb68471edd5d57e2fc481cac1f4fb9e1e67124574f9c8f4e0e13d1be4`): de vier routes en alle gebruikte
  schema's (`AlbumResponseDto`, `AssetResponseDto`, `ExifResponseDto`, `MetadataSearchDto`, `SearchFilter`,
  `SearchAssetResponseDto`, `UserAdminResponseDto`, `AlbumUserResponseDto`, `AssetVisibility`) zijn gelijk; alleen
  `ServerVersionResponseDto` kreeg een extra veld (`featureLevel`), dat de adapter niet gebruikt.
- Gebruikte routes (en niets anders):

  | Route | Recht van de sleutel | Gebruik |
  |---|---|---|
  | `GET /api/server/version` | geen (openbaar) | versiecontrole; zonder sleutel aangeroepen |
  | `GET /api/users/me` | `user.read` | eigen Immich-gebruikers-ID (eigendom van albums en foto's) |
  | `GET /api/albums` | `album.read` | eigen en met mij gedeelde albums |
  | `POST /api/search/metadata` | `asset.read` | metadata van foto's/video's, `size` 1000, `cursor`/`nextCursor` (sinds v3.2.0) |

  Sleutel in de header `x-api-key` (`securitySchemes.api_key`). Een gewone gebruikerssleutel met alleen deze drie
  rechten volstaat; een beheerderssleutel is niet nodig. Nooit gebruikt: miniaturen (`/api/assets/{id}/thumbnail`),
  originelen, personen/gezichten en elke schrijvende route.
- Ondersteund zijn `major.minor` 3.3 en 3.4 (`immich.SUPPORTED`). Elke andere versie geeft
  `versie_niet_ondersteund`: er wordt dan niets gelezen of verwijderd. Een nieuwe versie toevoegen = de OpenAPI van die
  tag opnieuw vergelijken en de tuple uitbreiden.

## Besluit
1. **Sleutel** (contract §3.10): `PUT /search/v1/sources/{id}/api-key` `{"api_key": "…"}` (eigenaar of beheerder,
   nooit een kinderprofiel; `Idempotency-Key`). Alleen voor `immich` en `jellyfin`, niet na intrekken. De sleutel gaat
   versleuteld in de kluis (`vault://bron/<bron-id>`, AES-256-GCM); de bronrij bewaart alleen de referentie. Het
   antwoord en de bronweergave tonen alleen `credential_last4`. Alleen tekens die in een header horen (geen spatie,
   regeleinde of stuurteken: geen headerinjectie), 16–512 tekens. Intrekken van de bron verwijdert ook de sleutel.
2. **Adres:** het bronadres doorloopt bij aanmaken/wijzigen `validate_hub_url` (contract §3.2: alleen
   `http(s)://host[:poort]`, IPv4 alleen canoniek, geen loopback, link-local, `0.0.0.0`/`::`, multicast, inloggegevens
   of pad) en de adapter controleert het **opnieuw** vlak voor het verbinden. Verbinden gaat via `HubClient`
   (`GuardedTransport`: elk opgelost adres opnieuw gecontroleerd, geen tweede DNS-vraag, geen redirects, geen proxy),
   met `http_connect_timeout_s` en `http_read_timeout_s` uit `config.py`. Loopback alleen met de ontwikkelvlag
   `allow_loopback_hub` (tests tegen een lokale simulator).
3. **Fouten** (de run mislukt, er wordt niets verwijderd; `error_code` plus een leesbare `melding_nl` in de runs-lijst,
   de log noemt alleen de bron-ID en de code, nooit de sleutel): `geen_sleutel`, `adres_ongeldig`, 401
   `sleutel_geweigerd`, 403 `sleutel_mist_recht`, time-out `bron_te_traag`, netwerk `bron_niet_bereikbaar`, andere
   status `bron_fout`, onverwachte vorm `antwoord_onleesbaar`.
4. **429:** `HubClient` wacht nooit korter dan `Retry-After` (seconden of HTTP-datum) en probeert dan opnieuw (hooguit
   `http_max_attempts`). Vraagt Immich langer dan 8 s te wachten, dan wordt er niet ingekort: de run mislukt met
   `bron_overbelast` en de beheerder vraagt later een nieuwe run aan.
5. **Witte lijst:** per album `albumName`, `description`, `startDate`/`endDate` (datum), `assetCount`, `shared`,
   eigenaar uit `albumUsers` en `updatedAt`; per foto/video `originalFileName`, `type`, `originalMimeType`,
   `localDateTime` (datum), `exifInfo.description`, `city`, `state`, `country`, `ownerId`, `visibility`,
   `isTrashed` en `updatedAt`. Al het andere (gezichten, personen, thumbhash, `originalPath`, GPS, checksum,
   camera, tags en onbekende velden) wordt genegeerd en komt nooit in de database. Geen beeldbytes.
6. **Zichtbaarheid:** documentsleutels `album/<id>` en `asset/<id>`. Een album krijgt `visibility='source'` (de hele
   toegangslijst van de bron) alleen als de sleutelhouder het bezit én in Immich deelt (`shared`); elk ander album
   (privé, of van iemand anders met mij gedeeld) en elke foto/video krijgt `visibility='owner'`. Foto's van een
   ander, in de prullenbak, `locked` (vergrendelde map) of `hidden` worden niet geïndexeerd (`niet_zichtbaar`).
   Wordt een gedeeld album privé, dan is dat bij de volgende run ook in de index zo (de ETag omvat de zichtbaarheid en
   de runner werkt een gewijzigde zichtbaarheid bij, ook bij gelijke tekst).
7. **Scope:** Immich kent geen `content.read`; de metadata is de geïndexeerde tekst en vereist `metadata.read`
   (`text_scope`). Zonder `metadata.read` wordt niets opgeslagen (`geen_metadata_scope`).
8. **Miniaturen** horen niet in de index. `GET /search/v1/documents/{id}/thumbnail` geeft `501
   capability_unavailable` (`search.thumbnail`): de Hub toont miniaturen via zijn eigen koppeling met Immich.
9. **Logadapter:** `logs` gebruikt de bestandenadapter (zelfde padregels, `openat` met `O_NOFOLLOW` en de
   `/proc/self/fd`-controle uit ADR-0018) en de verplichte redactie, voor logs ruimer (`redact_log_text`): bovenop `redact_document_text` ook elke
   lange, willekeurig ogende reeks (`TOKENISH_PATTERN`, ook een UUID) en waarden na sleutelwoorden als `key`, `session`,
   `cookie`, `sid`, `sig` en `auth` (zoals `?key=…`, `OPENAI_KEY=sk-…`, `Cookie: immich_session=…`). Gewone documenten
   houden de smallere redactie, zodat woorden als "author:" of "design:" vindbaar blijven. De runner snijdt
   logs per regel (`chunk_lines`): hele regels tot `ingest_chunk_chars`, zonder overlap; alleen een te lange regel
   wordt gesneden. Een logregel is uitsluitend tekst: niets in een log wordt geïnterpreteerd of uitgevoerd, en er gaat
   geen loginhoud naar de Hub.

## Grenzen (bewust)
- Per run staat de metadata van de hele bibliotheek in het geheugen (enkele honderden bytes per item, begrensd door
  `ingest_max_files`) en elke workerronde haalt hem opnieuw op. Bij een zeer grote bibliotheek overstappen op ophalen
  per pagina met een stabiele volgorde.
- Foto's in een gedeeld album blijven `owner`; zichtbaarheid per foto via gedeelde albums of partners: VERSIE 2.
- De simulator volgt de upstream-OpenAPI; gedrag van een echte Immich (filters, standaardwaarden, foutteksten) is
  NIET GEVALIDEERD (echte Immich met een API-sleutel van de gebruiker; valkuil V-002).

## Gevolgen
- `POST /search/v1/reindex` geeft `202` voor `immich` en `logs`; alleen `jellyfin` geeft nog `501` (S-P5-12). De
  zoekroute meldt `ingest: beschikbaar voor files, immich, logs; capability_unavailable voor jellyfin`.
- Nieuwe routes `PUT /search/v1/sources/{id}/api-key` en `GET /search/v1/documents/{id}/thumbnail` (501).
- Geen schemawijziging en geen migratie (`credential_ref`, `vault_secret` en `visibility` bestonden al).
