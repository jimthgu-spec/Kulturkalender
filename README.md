# Kulturkalender
Oversikt over alle lokal kultur arrangementer i nærheten

## Hvor kommer arrangementene fra?

`events.json` oppdateres automatisk hver natt av GitHub Actions
(`.github/workflows/oppdater-arrangementer.yml`), som kjører `scripts/fetch_events.py`.
Henteren bruker bare åpne og lovlige kilder (listen står i `data/sources.json`):

* **Ticketmaster Discovery API** – offisielt API, gratis nøkkel (se under).
* **Arrangørenes egne programsider** som publiserer maskinlesbar arrangementsdata
  (schema.org/Event, samme data som Google bruker). `robots.txt` respekteres, og det
  hentes høyst én side i sekundet per nettsted.
* **Kalenderstrømmer** (iCal) og WordPress-kalendere med åpent API.

Facebook, Eventim og andre tjenester uten åpent API eller som forbyr automatisk
innhenting brukes ikke. Manuelt registrerte arrangementer beholdes og berikes.

For hvert arrangement lagres `firstSeen` (første gang det ble funnet, brukes i fanen
«Nye») og `salesStart` / `presaleStart` (billettslipp, brukes i «Billetter nå»).
Passerte arrangementer fjernes automatisk. Hver kjøring viser en tabell over kildene
under *Actions → Oppdater arrangementer*.

### Ticketmaster-nøkkel

1. Lag en gratis konto på <https://developer.ticketmaster.com/> og åpne *My Apps*.
   Kopier **Consumer Key**.
2. I GitHub-repoet: *Settings → Secrets and variables → Actions → New repository secret*.
   Navn: `TM_API_KEY`, verdi: nøkkelen.
3. Kjør *Actions → Oppdater arrangementer → Run workflow* for å hente med en gang.

### Legge til en kilde

Legg til en linje i `data/sources.json` (`type`: `jsonld`, `ical`, `tribe` eller
`ticketmaster`). Kjør `python scripts/fetch_events.py --dry-run --only <id>` for å teste.
