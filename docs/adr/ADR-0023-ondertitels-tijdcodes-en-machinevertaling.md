# ADR-0023 — Ondertitels met tijdcodes ("Zoek moment") en de herkomst "machinevertaling"

Status: aanvaard · Datum: 2026-11-29 · Fase: P5 (stap S-P5-16) · Excel: B07-004, C1.3-ZPA-14 (deel Δ-ZK-1)
Bouwt voort op: ADR-0007 (datamodel, `transcript_ref`, tijdcodes alleen als volledig paar), ADR-0019 (rijbeveiliging),
ADR-0021 (Jellyfin-adapter en kinderfilter); B03 hoofdstuk 18 (Δ-ZK-1) en F3 (`MarkerTitle` "Machinevertaling").

## Context
B07-004 vraagt bestaande ondertitels doorzoekbaar te maken met een tijdcode en een deeplink naar de speler, zonder
mediabestanden te wijzigen en zonder tijdcodes te verzinnen voor media zonder ondertitel. Δ-ZK-1 vraagt dat
machinevertalingen uit Jelly Leon (F3) alleen met herkomst `machine_translation` in de index komen. De kolom
`transcript_ref.origin` (`String(20)`, waarden `existing`, `asr_opt_in`) had de vorm die Δ-ZK-1 aanneemt; er was nog
geen verband tussen een fragment (`chunk`) en het transcript waar het uit kwam.

## Besluit
1. **Schema (migratie 0005).** `ck_transcript_ref_origin` staat nu ook `machine_translation` toe.
   `chunk.transcript_id` wijst via `(transcript_id, document_id)` → `transcript_ref(id, document_id)` naar het
   transcript (cascade bij verwijderen). `ck_chunk_transcript_for_timecode`: een fragment met tijdcodes heeft altijd
   een transcript. De bestaande regels `timecode_pair` en `timecode_order` blijven. Alleen afgeleide indexdata;
   de weg terug verwijdert machinevertalingen uit de index en wist de ETag en inhoudshash van die documenten, zodat
   de volgende run ze opnieuw leest en de fragmenten opnieuw opbouwt.
2. **Lezen (alleen met scope `transcripts.read`).** De Jellyfin-adapter vraagt dan `fields=…,MediaStreams,Path` (de sporen
   die de server al kent; nooit afspeelinformatie, zodat de server niets gaat analyseren, V-110) en per **extern
   tekstspoor** `GET /Videos/{id}/{id}/Subtitles/{index}/Stream.json` (route `GetSubtitle` uit de vastgelegde OpenAPI
   van Jelly Leon 12.4.0; formaat `json` = `JsonWriter` van de server: `TrackEvents` met `StartPositionTicks` en
   `EndPositionTicks`). Ingebedde en beeldondertitels worden niet gevraagd: die laat de server eerst met ffmpeg uit
   het mediabestand halen. Zonder de scope gaat er geen enkel ondertitelverzoek naar de server. Die route roept op de server `GetPlaybackMediaSources` met probe
   aan: bij een `.strm` of een video zonder videostroom zou de server analyseren en schrijven. Daarom vraagt de adapter
   ook `Path` (alleen om `.strm` te herkennen, nooit opgeslagen) en vraagt hij voor zulke items, en voor items zonder
   pad, geen enkel spoor (V-110).
3. **Herkomst.** Een spoor waarvan `Title` of `DisplayTitle` het woord `Machinevertaling` bevat (het standaard
   `MarkerTitle`-token van F3, als heel woord) krijgt `machine_translation`, elk ander extern spoor `existing`.
4. **Fragmenten.** Opeenvolgende regels vormen samen een fragment tot `ingest_chunk_chars` tekens en hooguit 10 s
   (`CUE_SPAN_MS`); begin en eind komen uit de regels zelf. Opmaak (`<i>`, `{\an8}`) gaat eruit, geheimen worden
   geredigeerd zoals bij andere tekst. Een regel zonder geldig tijdpaar valt weg; er wordt niets aangevuld.
5. **Zoekresultaat.** Een fragment uit een ondertitel geeft `tijdcode` (`start_ms`, `eind_ms`), `deeplink`
   (`<base_url van de bron>/web/#/details?id=<item>`) en altijd `herkomst` (`soort`, `waarde`, `taal`,
   `machinevertaling`, `label_nl`). Het label komt uit een vaste tabel per toegestane herkomst; een onbekende waarde
   geeft een fout in plaats van een resultaat zonder label. Een fragment zonder ondertitel heeft geen van deze velden.
   De ACL en het kinderfilter gelden ongewijzigd: een fragment hoort bij zijn document.
6. **Fouten.** Een spoor dat niet te lezen is, slaat alleen dat spoor over (teller `ondertitel_<code>`); het item
   blijft in de index met ETag `…-onvolledig`, zodat de volgende run het spoor opnieuw probeert. Na een geweigerde
   sleutel of een onbereikbare server worden de overige sporen in die run niet meer gevraagd
   (`ondertitel_niet_gevraagd`). Een antwoord groter dan `ingest_max_file_bytes` geldt als niet te lezen.
7. **Spraakherkenning** (B07-004 "video ASR opt-in") is niet gebouwd: geblokkeerd tot besluit BG-06 en S-P5-20. Er
   is geen route die spraakherkenning start; `kind 'asr'` kan alleen met `origin 'asr_opt_in'` (database-CHECK).

## Gevolgen en grenzen
- De ETag van een item volgt de lijst ondertitelsporen, niet hun inhoud: de server geeft per spoor geen hash of
  datum. Een ander bestand onder hetzelfde spoor wordt pas gezien als de metadata of de sporen wijzigen.
- Wijzigt de beheerder het `MarkerTitle`-token op de server, dan herkent de adapter de machinevertaling niet meer
  (vervolgpunt: broninstelling, samen met BG-19).
- Alleen de eerste mediabron van een item (mediabron-id = item-id); andere versies niet.
- De deeplink opent het item in de webclient; de stock-webclient neemt geen startpositie uit het adres over. Het
  adres is `base_url` van de bron: is dat een intern adres, dan werkt de link alleen binnen dat netwerk.
- NIET GEVALIDEERD: echte bibliotheek; spraakherkenning op video (model-app nodig).
