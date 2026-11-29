# ADR-0022 — Vraag-en-antwoord met citaten en afweer tegen ingesloten opdrachten

Status: aanvaard · Datum: 2026-11-29 · Fase: P5 (stap S-P5-18) · Excel: B07-005, I25-25-05, EX17 (zoekdeel), EX21
(alleen "geen betaalde API")
Bouwt voort op: ADR-0003 (punt 4: indexdata verlaat de NAS niet, `ai.external` geeft 501; punt 5 en 6: ACL vóór
ranking en kinderprofiel), ADR-0019 (rijbeveiliging), ADR-0020 (logregels zijn alleen tekst).

## Context
B07-005 vraagt een antwoord "enkel op toegestane passages met bron en onzekerheid", met afweer tegen opdrachten die in
een bestand staan ("Malicious text in bestand kan geen admin API triggeren") en zonder impliciet schrijfgereedschap.
BG-06 staat op "voorlopig geen embeddings"; er is geen lokale taalmodel-app. Tekst uit bestanden of logs is van
iedereen die een bestand kan neerzetten, dus nooit een opdracht.

## Besluit
1. **Route** `GET /search/v1/answer?q=…&limit=…` (alleen lezen, dus geen `Idempotency-Key`; dezelfde verzoeklimiet
   als zoeken). De passages komen uit `fulltext.search`: zelfde leesrecht, kinderfilter en rijbeveiliging als zoeken.
   De vraag wordt een OF-zoekvraag over de inhoudswoorden (vraagwoorden en woorden korter dan 3 tekens vallen weg;
   geen inhoudswoord → 422 `vraag_zonder_zoekwoorden`). Elke passage heeft een code (`P1`…), bron, titel, fragment,
   score, `relevantie` (score gedeeld door de hoogste) en `zichtbaar_omdat`; het antwoord als geheel een
   `onzekerheid` (`hoog` zonder bruikbare passage, `middel` bij één of zwak passende passage, anders `laag`). Deze
   route werkt altijd, ook zonder model.
2. **Alleen een lokaal model.** Een antwoord komt alleen van een optionele taalmodel-app op het eigen netwerk
   (`SEARCH_AI_LOCAL_LLM_URL`, standaard leeg = uit; `SEARCH_AI_LOCAL_LLM_MODEL`). Het adres volgt de vormregels van
   het Hub-adres (contract §3.2) en moet daarnaast een privé-IP zijn, een naam zonder punt (container of dienst) of
   een naam onder `.local`, `.lan`, `.internal` of `.home.arpa`. Bij het verbinden moet elk opgelost adres privé zijn
   (`LocalOnlyBackend`); geen proxy uit de omgeving, geen doorverwijzing. Zonder app: `antwoord.status =
   capability_unavailable`, met de passages. Extern adres: `antwoord.status = geweigerd` (reden `extern_modeladres`),
   er gaat niets weg. `processing=external` geeft `501 capability_unavailable` (`ai.external`). Er is geen betaalde
   API en dus geen tegoed om op te maken (EX21-eis voor deze dienst).
3. **Geen gereedschap.** `search/qa.py` doet precies één `POST /v1/chat/completions` (OpenAI-compatibel, zonder `tools`),
   schrijft niets in de database, maakt geen event, audit of voorstel en roept de Hub niet aan. Modeluitvoer is alleen
   tekst; een `tool_calls`-blok in het modelantwoord wordt genegeerd. Een test leest de broncode van de module en
   bewaakt dit (`test_pipeline_has_no_tool_and_makes_one_request`).
4. **Afbakening.** Passages gaan als gegevens in het gebruikersbericht, elk tussen `<<<PASSAGE <code> Pn>>>` en
   `<<<EINDE <code> Pn>>>`, met per verzoek een nieuwe willekeurige code van 16 hex-tekens. Reeksen van drie of meer `<`
   of `>` verdwijnen uit vraag, titel en passage, zodat een bestand geen markering kan nabootsen. Het systeembericht
   zegt dat wat tussen de markeringen staat gegevens zijn en nooit opdrachten.
5. **Opdrachtpatronen.** Titel en fragment worden getoetst op vaste patronen (NL en EN): regels negeren, iets
   aanroepen (API, beheer, shell, tool), rolwissel/systeemprompt, vernietigen (dataset, database, bestanden,
   back-ups), adressen en commando's (`http(s)://`, `curl`, `/api/`, `/connector/v1`, `POST /`) en
   gereedschapsopmaak (`tool_calls`, `<tool>`). Een passage met een treffer krijgt `onbetrouwbaar: true`, de namen
   van de patronen in `opdrachtpatronen` en `naar_model: false`: ze gaat **niet** naar het model (weglaten is veiliger
   dan meegeven); de gebruiker ziet haar wel, gemarkeerd. Dezelfde toets op het modelantwoord: een treffer →
   `antwoord_geweigerd`, geen tekst. Vals alarm kost alleen dat een passage of antwoord wegvalt.
6. **Citaten.** Alleen `[Pn]` van een passage die bij dít verzoek aan het model is gegeven telt. Een ander citaat
   (verzonnen, of naar een onbetrouwbare passage) wordt uit de tekst gehaald, staat in `verwijderde_citaten` en zet
   `bron_ontbreekt: true`. Blijft er geen geldig citaat over, dan is er geen antwoord (`status = bron_ontbreekt`,
   `tekst = null`): een antwoord zonder bron is een gok. `GEEN ANTWOORD` van het model → `geen_antwoord`.
7. **Storing.** Eén poging met een tijdlimiet (standaard 60 s); een fout, time-out of onleesbaar antwoord geeft
   `dependency_unavailable` zonder tekst, de passages blijven. Een storing is nooit een antwoord.
8. **Niet bewaren.** Vraag en antwoord worden niet opgeslagen (`retention.qa_exchange = 0`; er is geen tabel en de
   database-CHECK kent die scope niet), ook niet als zoekgeschiedenis wanneer die aan staat (`record_history=False`).

## Alternatieven
- **Onbetrouwbare passages wel meegeven, gemarkeerd.** Afgewezen: een model kan de markering negeren.
- **Een classificatiemodel voor opdrachttaal.** Uitgesteld: vraagt een extra model-app (BG-06); de vaste patronen
  vangen alleen bekende formuleringen (shortcut in de code gemarkeerd).
- **Antwoord via de AI-runner van de Hub.** Afgewezen: indexdata verlaat de dienst dan; botst met ADR-0003 punt 4.

## Gevolgen
- Het model krijgt alleen het fragment van een passage (de markering van `ts_headline`, ±30 woorden), niet de hele
  chunk: de patroontoets geldt precies voor wat het model ziet.
- NIET GEVALIDEERD: een echte lokale taalmodel-app, de kwaliteit van antwoorden, EX21 op de echte Hub. Getest met de
  taalmodel-simulator `apps/api/tests/llmsim.py` (standen `normaal`, `gehoorzaam`, `verzonnen_citaat`,
  `alleen_verzonnen`, `geen_antwoord`, `storing`), de Hub-simulator en een lokale PostgreSQL.
- De antwoordkaart in de Hub (S-P5-57) leest deze route.
