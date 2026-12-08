# Statuspagina: de P5-functies (S-P5-24)

Naast `PEIL_REVIEW.md`. Alleen toestanden en symbolen die Peil 1.1.1 al kent (ADR-0016): `gezond` (groen, vinkje),
`beperkt` (amber), `verouderd` (grijs, telt als Onbekend), `gate` *Niet ingesteld* (open instelling, telt niet mee),
`nog-niet` *Nog niet beschikbaar* (zandloper, `reden_code` `capability_unavailable`, telt niet mee). Een nieuwe toestand
is een wijziging van de ontwerptaal en hoort hier niet.

## Drie toestanden per rij

| Rij | Gebouwd en in gebruik | Gebouwd maar uit (geen model-app of nog geen run) | Niet gebouwd, open besluit |
|---|---|---|---|
| **Indexeren** | `gezond` *Gezond*: "In gebruik; laatste indexrun <tijd>." | `gate` *Niet ingesteld*: "Nog geen bron geïndexeerd: voeg een bron toe en geef toestemming." (geen check in de connector). Wel een actieve bron maar nog geen afgeronde run: `verouderd` *Verouderd* (telt als Onbekend, nooit groen): "Nog geen indexrun afgerond voor de actieve bron." | n.v.t. |
| **Semantisch zoeken** | n.v.t. | n.v.t. | `nog-niet` *Nog niet beschikbaar*: "Besluit BG-06: embeddings staan uit." |
| **Vraag-en-antwoord met bronnen** | `gezond`: passages met bron en een antwoord via de lokale taalmodel-app | `gate` *Niet ingesteld*: "Geen taalmodel-app ingesteld: je krijgt passages met bron, geen uitgeschreven antwoord." | n.v.t. |
| **Spraak en persoonlijke AI** | `gezond`: getypte sessies, intenties en uitspraak (tts); vaste zin | `gate` *Niet ingesteld*: getypte sessies en intenties werken, geen tts-app ingesteld; vaste zin | n.v.t. |
| **Spraak herkennen** | n.v.t. | n.v.t. | `nog-niet`: "Besluit BG-06: spraak-naar-tekst staat uit. Er wordt niets opgenomen." + vaste zin |

De vaste zin **"Typen in de Hub blijft altijd mogelijk"** staat in elke toestand van beide spraakrijen.

## Afwijkingen (alleen bij een meting)

- Laatste indexrun mislukt of niet beschikbaar: rij *Indexeren* en een controle *Indexeren (laatste run)* worden
  `beperkt`; het totaal is hooguit *Beperkt*, nooit *Alles gezond*.
- Laatste indexrun ouder dan 2 dagen (`limits.max_age_s.indexering`): `verouderd` (grijs) met de tijd van de run, telt als
  Onbekend, nooit groen (V-051).
- Model-app ingesteld maar onbereikbaar: de rij wordt `beperkt` en de controle *Lokale taalmodel-app* of *Lokale
  tts-app* meldt `engine_unavailable`.
- Een model-app die uit staat is **geen** controle en maakt het totaal niet slechter; de rij toont *Niet ingesteld* en
  telt in de zin "n instellingen staan nog open".

## Connector

`discover.functions` zegt per functie de echte stand (zelfde indeling); `health.checks` krijgt de eigen namen
`indexering`, `taalmodel` en `spraak_tts` (contract §6: vaste namen plus eigen namen), met `observed_at`; `indexering`
ook met `max_age` in `discover.limits.max_age_s`. `search.semantic` en `ai.external` blijven `capability_unavailable`.
