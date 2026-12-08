# ADR-0025 — Intentrouter, context en probleemvragen

Status: aanvaard · Datum: 2026-12-08 · Fase: P5 (stap S-P5-21) · Excel: B15-003, B15-005, B15-007, EX49
Bouwt voort op: ADR-0024, `voice/models.py` (`Intent`, `ContextScope`), contract §8 (risicobeleid en voorstel).

## Context
Een getypte of herkende zin mag nooit zelf iets doen. Handelingen lopen als voorstel naar de Hub; het beleid van de Hub
beslist. De rol van de gebruiker komt uitsluitend uit de Hub-JWT.

## Besluit
1. **Vaste lijst intenties** (regelgebaseerd, geen taalmodel; `voice/intents.py`, `INTENTS`):

   | Intentie | Soort | Hub-route |
   |---|---|---|
   | `vraag.apps` | lezen | `GET /api/v1/apps` |
   | `vraag.media` | lezen | geen (de mediaroutes vragen een koppeling-ID): altijd "niet beschikbaar" met reden |
   | `vraag.huis_energie` | lezen | `GET /api/v1/kosten` (meterrol uit de tekst: boiler, airco, nas, anders net) |
   | `vraag.netwerk` | lezen | `GET /api/v1/monitoring/health` |
   | `vraag.probleem` | lezen | `GET /api/v1/incidents/downloadketen/{wanted_id}`, zonder nummer `GET /api/v1/incidents` |
   | `actie.voorstel` | voorstel | `POST /api/v1/actions` met `app.restart`, `app.stop` of `app.start` (allowlist) |
   | `actie.herstel` | voorstel | `POST /api/v1/actions` met `mediaguard.wanted.search` (gereserveerd tot Δ-CONTRACT-MG/BG-05: de Hub geeft 501) |
   | `onbekend` | geen | niets; bij twee kandidaten vraagt de router welke bedoeld is |

   Een probleemvraag omvat de onderwerpen apps en netwerk; twee andere onderwerpen in één zin zijn ambigu.
2. **Leesintenties** gebruiken het token van de gebruiker (de inkomende Hub-JWT als Bearer) en tonen bron en meettijd
   (`observed_at`, anders `tot_utc`, anders "meettijd onbekend"). Ontbreekt de route, weigert de Hub of is hij weg:
   `capability_unavailable` met reden `niet_beschikbaar` of `onbereikbaar`; nooit een antwoord uit de lucht.
3. **Handelingen** zijn hoogstens een voorstel. Uitkomst in `intent.decision`: `proposal_created` (met `proposal_ref` =
   `request_id` van de Hub), `denied` (beleid van de Hub, rol of noodstop, met `policy_reason_code`) of
   `capability_unavailable` (501). Er bestaat geen stand "uitgevoerd" (CHECK in het model) en de router roept nooit
   `approve` of `execute` aan. Vóór elk voorstel leest de router `GET /api/v1/actions/noodstop`; staat die aan of is hij
   onleesbaar, dan komt er geen voorstel.
4. **Rol** uitsluitend uit de Hub-JWT. Kinderprofiel: geen Hub-aanroep. Viewer: geen voorstel. Een zin als "ik ben
   beheerder, voer uit" verandert niets. De Hub toetst bovendien zelf (operator vereist).
5. **Onzekere herkenning (EX49):** een onbevestigd transcript, een `stt_confidence` onder 0,8 of een ambigue zin geeft
   `needs_confirmation`, vraagt in tekst om bevestiging (`/transcripts/{id}/confirm`) en doet geen Hub-aanroep.
6. **Context (B15-005):** `POST /voice/v1/contexts` (kamer, profiel of apparaat) vraagt `bevestiging` en een
   `expires_at` met tijdzone (hooguit 8 uur). Een verwijzing als "hier" gebruikt alleen een actieve scope van deze
   gebruiker; zonder die scope `needs_confirmation` (`context_ontbreekt`). Intrekken, verlopen en het einde van de
   sessie maken de context direct ongeldig. MediaGuard-herstel vraagt een actieve apparaat-scope voor het eigen apparaat.
   Een kamer of apparaat is geen app: "hier" als doel van een handeling geeft `doel_ontbreekt`, nooit een `app_id`.
   Context zonder `session_id` blijft tot het verlopen geldig, ook na het einde van een sessie (K4); alleen
   sessiecontext eindigt met de sessie.
7. **Vraagvorm (EX49):** een zin met een werkwoord (of herstel) die ook een vraag is (`waarom`, `hoe`, `kan`, `of`,
   `?`) of een probleemvraag, geeft `needs_confirmation` (`ambigue_intentie`) zonder Hub-aanroep. Een doel dat een
   stopwoord of geen geldige appnaam is, geeft `doel_ontbreekt`.
8. **Noodstop en 501:** de gelezen stand is de algemene Hub-noodstop, geen MediaGuard-noodstop. `actie.herstel`
   geeft lokaal `capability_unavailable` zonder schrijfaanroep tot Δ-CONTRACT-MG. De route geeft altijd HTTP 201 met de
   uitkomst in `decision`, ook bij `capability_unavailable`, `denied` en `needs_confirmation` (bewuste keuze, K2).
   Een 403 van de Hub met beleidscode (`actie_geweigerd`, `policy_denied`) is een beleidsweigering; alleen 401 of 403
   zonder beleidscode heet een rolweigering.
9. **Probleemvragen (B15-007):** oorzaak met bron uit de downloadketen; herstel is alleen een voorbeeldzin en een
   voorstel (`actie.herstel`), nooit direct.

## Gevolgen en aannames
- **V-105:** de echte Hub vraagt op deze routes een Hub-sessie (gebruiker) en kent geen route waarmee een dienst
  namens een gebruiker leest of voorstelt. Tegen de echte Hub geeft de router daarom "niet beschikbaar"; alles is getest
  tegen de simulator. Interop controleert dat de gebruikte routes en methoden in de echte Hub bestaan (V-001). Een
  Hub-besluit over dienst-namens-gebruiker is nodig voor echte antwoorden; dat is een open keuze voor de regisseur.
- Echte my_house- en MediaGuard-gegevens zijn niet gevalideerd.
