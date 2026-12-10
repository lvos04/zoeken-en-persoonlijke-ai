# Vertaalapp `mt` installeren als standaard TrueNAS Custom App

*mt* is de optionele vertaalapp van het TrueNAS Home Platform (S-P5-103, B03-044): Engels naar Nederlands met OPUS-MT
via CTranslate2, alleen CPU. De app is **standaard uit**: installeer hem alleen als je machinevertaling wilt. Het model
zit in de image en wordt bij elke start op sha256 gecontroleerd; de app downloadt niets, zet niets om en heeft geen
uitgaand verkeer nodig. Je installeert hem met het **gewone Custom App-formulier**: geen YAML, geen *Install via YAML*,
geen docker compose, geen terminal, geen wachtwoorden, geen verplichte omgevingsvariabelen.

> **Verificatiestatus: NIET GEVALIDEERD (echte NAS).** De image wordt in de CI gebouwd en met een rooktest gestart
> (`deploy/mt/smoke-test.sh`, intern netwerk zonder uitgaand verkeer). Het TrueNAS-formulier, het geheugen- en
> CPU-gebruik en de vertaalsnelheid op de NAS zijn niet gemeten. Vul je eigen poolnaam en dataset in, nooit de
> voorbeelden.

> **Release 0.2.0.** De tag hieronder hoort bij release `0.2.0` (vaste tag + digest, contract §9). Voor een volgende
> release vind je `tag` en `digest` in de releasebijlage `mt-digests.json` (tijdens de bouw `release/mt-digests.json`).

## Wat je nodig hebt

| Wat | Waarde |
|---|---|
| Image | `ghcr.io/lvos04/mt` |
| Tag | `0.2.0@sha256:8f46bbc24e25928d41d6f997de93c55e08c454824338016b18229fb5d587212a`; nooit `latest` |
| Poort | container `30470` → host `30470` (voorstel; de Hub controleert vooraf op conflicten) |
| Opslag | één kleine dataset → `/appdata` (alleen het API-geheim) |
| Omgevingsvariabelen | geen |
| Middelen | 2 CPU's, 1024 MiB geheugen (voorstel; NIET GEVALIDEERD op de NAS) |
| GPU | geen |

## 1. Dataset maken

**Datasets** → kies je pool → **Add Dataset**: Name `mt` (onder je apps-dataset), Dataset Preset **Apps**.

Direct daarna, verplicht: **Strip ACL (recursief)**. Kies bij de dataset `mt` **Edit Permissions → Strip ACL**,
vink recursief aan en zet eigenaar en groep op `apps` (568). De preset Apps geeft via de ACL ook `group@` en
builtin_users (545) schrijfrechten; zonder Strip ACL kan het API-geheim leesbaar worden voor andere lokale gebruikers.
Bij de eerste start maakt de app gebruiker `568` (apps) eigenaar van `/appdata` en `/appdata/secrets`. Andere mappen
raakt de app niet aan.

## 2. Custom App aanmaken

**Apps** → **Discover Apps** → **Custom App**:

| Sectie | Veld | Waarde |
|---|---|---|
| Application Name | | `mt` |
| Image Configuration | Repository | `ghcr.io/lvos04/mt` |
| | Tag | `0.2.0@sha256:8f46bbc24e25928d41d6f997de93c55e08c454824338016b18229fb5d587212a` |
| | Pull Policy | *Pull the image if it is not already present on host* |
| Container Configuration | Entrypoint / Command | beide leeg laten |
| | Timezone | jouw tijdzone |
| | Restart Policy | *Unless Stopped* |
| | Environment Variables | leeg laten |
| | Disable Builtin Healthcheck | **uit** (de image controleert zelf of `/readyz` HTTP 200 geeft) |
| Security Context | Privileged | **uit** |
| | Capabilities | geen toevoegen |
| | Custom User | **uit** (de app start als root alleen om `/appdata` aan 568 te geven en draait daarna als 568, zonder capabilities en met no_new_privs) — of **aan met User ID en Group ID `568`** |
| Network Configuration | Host Network | **uit** |
| | Ports → Add | Container Port `30470`, Host Port `30470` (kies een vrije hostpoort als deze bezet is), Protocol TCP |
| Storage Configuration | Add → Type **Host Path** | Host Path: je dataset uit stap 1, Mount Path `/appdata`, Read Only **uit** |
| Resources Configuration | CPU / Memory | 2 CPU's, 1024 MiB |
| GPU Configuration | | niets selecteren |

Klik **Install**. De eerste start duurt even: de app controleert het artefact en doet een zelftest. Daarna staat de
app op *Running* en geeft `/readyz` HTTP 200.

## 3. Het API-geheim

Elke vertaalaanvraag heeft `Authorization: Bearer <geheim>` nodig; zonder of met een verkeerd geheim volgt 401. Het
geheim maakt de app bij de eerste start zelf aan in het bestand `secrets/mt_api_key` op je dataset (0600, eigenaar
568) en verandert daarna niet. De dienst die de vertaalapp gebruikt, leest dat bestand; het geheim staat nooit in de
log en nooit in het formulier. Wil je een nieuw geheim: stop de app, verwijder `secrets/mt_api_key` en start de app.

## 4. Controleren

- `http://<NAS-adres>:30470/healthz` geeft HTTP 200 (`{"status":"ok"}`).
- `http://<NAS-adres>:30470/readyz` geeft HTTP 200 met de artefact-sha256 uit `apps/mt/MODEL.json`. Bij 503 staat de
  reden in het antwoord (bijvoorbeeld `model_sha256_afwijkend` of `geheim_onbruikbaar`) en in de app-log.

## Wat de app niet doet

- Geen download en geen omzetting op de NAS: het model is vooraf buiten de NAS omgezet (`docs/mt-model.md`).
- Geen tekst in de log: alleen methode, pad, status en duur.
- Geen andere taalparen dan en-nl: een ander paar geeft 422 `language_pair_unsupported`.

## Verwijderen

**Apps** → `mt` → **Delete**. Verwijder daarna desgewenst de dataset; die bevat alleen het API-geheim.
