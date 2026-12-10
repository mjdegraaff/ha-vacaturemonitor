# Vacaturemonitor voor Home Assistant

Een AppDaemon-app die een paar keer per dag vacatures op **LinkedIn** en **Indeed** zoekt, ze filtert en beoordeelt op jouw zoekprofiel, en je tophits als melding op je telefoon stuurt. Alles staat overzichtelijk op een eigen dashboard, met schuifbalken voor reistijd en score, en 👍/👎 om de score bij te sturen.

Het zoekprofiel hoef je niet zelf te schrijven: **zet je cv in een map en de app maakt er een profiel van** (eenmalig via de Claude API, kosten een paar cent).

## Wat het doet

- Zoekt 4× per dag (instelbaar) met 15–30 zoektermen op Indeed, en 2× per dag ook op LinkedIn.
- Haalt dubbele vacatures weg (zelfde functie bij dezelfde organisatie).
- Filtert duidelijke missers weg: te junior, verkeerde vakgebieden, salaris te laag, te weinig uren, reistijd te lang. Weggefilterde vacatures blijven zichtbaar met de reden, zodat je kunt controleren dat er niets gemist wordt.
- Geeft elke vacature een score van 0–100 op basis van titel, vakbegrippen, organisatie, niveau en salaris. Met 👍/👎 leert de score bij.
- Berekent de reistijd met de auto vanaf je huis (zone.home) met OpenStreetMap.
- Meldingen: tophits direct (niet 's nachts), de rest één keer per dag in een bundel.
- Optioneel: elke vacature ook laten beoordelen door Claude (AI), met maandbudget.

## Wat je nodig hebt

- Home Assistant met de **AppDaemon**-add-on.
- De Home Assistant-app op je telefoon, voor meldingen.
- Voor het profiel uit je cv: een **Claude API-sleutel** (console.anthropic.com, een paar euro tegoed is ruim genoeg). Zonder sleutel kan het ook: dan vul je `profiel.json` zelf in (zie `profiel_voorbeeld.json`).

## Installatie

### 1. Python-pakketten in AppDaemon

Instellingen › Add-ons › AppDaemon › Configuratie. Zet bij **Python packages**:

```yaml
python_packages:
  - python-jobspy
  - pypdf
```

Sla op en herstart AppDaemon.

### 2. De app installeren

**Via HACS (aanbevolen, dan krijg je updates):**

1. HACS › ⋮ › Instellingen: zet **AppDaemon apps discovery & tracking** aan.
2. HACS › ⋮ › **Custom repositories**: plak de link van deze repository, categorie **AppDaemon**, en voeg toe.
3. Zoek "Vacaturemonitor" in HACS en download.

HACS zet de app in `/config/appdaemon/apps/vacaturemonitor/`. Gebruik je de nieuwe AppDaemon-add-on (map `addon_configs/a0d7b954_appdaemon`), zet dan in `appdaemon.yaml` onder `appdaemon:` de regel `app_dir: /homeassistant/appdaemon/apps`, zodat AppDaemon die map leest.

**Handmatig:** kopieer de map `apps/vacaturemonitor` uit deze repository naar de `apps`-map van AppDaemon.

### 3. De app aanzetten in apps.yaml

Voeg dit toe aan `apps.yaml` (in de apps-map van AppDaemon):

```yaml
vacaturemonitor:
  module: vacaturemonitor
  class: Vacaturemonitor
  anthropic_api_key: !secret anthropic_api_key   # weglaten als je geen sleutel hebt
  personen:
    person.jouw_naam:
      naam: Jouw naam
      notify: notify.mobile_app_jouw_telefoon
```

Zet de sleutel in `secrets.yaml` **van AppDaemon** (naast `appdaemon.yaml`):

```yaml
anthropic_api_key: sk-ant-...
```

Je vindt de naam van je notify-dienst onder Ontwikkelhulpmiddelen › Acties: zoek op `notify.mobile_app`.

### 4. Script en dashboard

- **Script:** maak een nieuw script, kies ⋮ › Bewerken in YAML en plak de inhoud van [`ha/script_vacatures_actie.yaml`](ha/script_vacatures_actie.yaml). Het script-id moet `vacatures_actie` zijn.
- **Kaart:** de app zet `vacature-card.js` zelf in `/config/www/vacaturemonitor/`. Voeg hem toe als bron: Instellingen › Dashboards › ⋮ › Bronnen › + Bron toevoegen, URL `/local/vacaturemonitor/vacature-card.js?v=2.0.0`, type **JavaScript-module**. (Staat het bestand er niet, kopieer het dan zelf uit de app-map.)
- **Dashboard:** maak een nieuw dashboard met URL `vacature-monitor` en plak de inhoud van [`ha/dashboard.yaml`](ha/dashboard.yaml) in de raw-configuratie-editor.

### 5. Je cv erin zetten

De app maakt een **gegevensmap** naast zijn apps-map, met daarin een map `cv`:

| AppDaemon-variant | Gegevensmap |
|---|---|
| Nieuwe add-on (`addon_configs`) | `addon_configs/a0d7b954_appdaemon/vacaturemonitor/` |
| Oude opzet (`/config/appdaemon`) | `/config/appdaemon/vacaturemonitor/` |

Het exacte pad staat ook op het dashboard. Zet je cv (**pdf, docx of txt**) in de map `cv`, bijvoorbeeld via de Samba-share of de File editor. Binnen 10 minuten maakt de app `profiel.json` en start hij de eerste zoekronde. Je kunt ook op **📄 Profiel uit cv** op het dashboard drukken.

**Tip:** zet in dezelfde map een bestand `wensen.txt` met je wensen in gewone taal, bijvoorbeeld:

```
Minimaal 32 uur, salaris rond 5.500 bruto. Liefst in de energie- of zorgsector.
Geen detachering, geen sales. Leidinggevende functies vind ik ook interessant.
Max. 1,5 uur reizen.
```

Die wensen gaan voor op wat de app uit je cv afleidt. Pas je `wensen.txt` of je cv aan, dan maakt de app een nieuw profiel.

## Het profiel verfijnen

`profiel.json` staat in de gegevensmap en wordt bij elke zoekronde opnieuw gelezen. Pas gerust aan:

| Veld | Wat het doet |
|---|---|
| `zoektermen` | wat er op LinkedIn/Indeed gezocht wordt |
| `titels_kern` / `titels_verwant` / `titels_breed` | woorden in de functietitel: +40 / +25 / +10 punten |
| `kernbegrippen` | vakbegrippen in de vacaturetekst: +5 per stuk (max. 30) |
| `organisaties` | voorkeursorganisaties: +15 |
| `zwaarte_woorden` | niveau in de titel (senior, lead…): +10 |
| `uit_junior`, `uit_titel`, `organisaties_uit` | wegfilteren op titel of organisatie |
| `uit_tekst_regels` | wegfilteren op onderwerp in de tekst, met uitzonderingen (`tenzij`) |
| `sporen` | richtingen om op te filteren op het dashboard |
| `min_salaris_max` | vacatures met een lager maximum (per maand) vallen af; 0 = uit |
| `salaris_bonus_vanaf` | maandsalaris vanaf waar een vacature +10 krijgt; 0 = uit |
| `min_uren` | minder uren per week valt af; 0 = uit |
| `max_reistijd_min` | maximale reistijd (en het maximum van de schuifbalk) |
| `drempel_dashboard` / `drempel_top` | vanaf welke score een vacature getoond / direct gemeld wordt |

Heb je `profiel.json` zelf aangepast, dan overschrijft de app het niet meer bij een nieuw cv: hij schrijft dan een voorstel naar `profiel_voorstel.json`.

## Optioneel: AI-beoordeling per vacature

Standaard telt alleen de regelscore (gratis). Wil je elke vacature ook door Claude laten lezen en beoordelen, zet dan in `apps.yaml`:

```yaml
  ai_beoordeling: true
  budget_eur: 10        # maximaal per maand; daarna weer alleen de regelscore
```

Let op: dit kost per maand al snel tientallen euro's. Het budget stopt de AI zodra het op is.

## Overige instellingen (apps.yaml)

| Instelling | Standaard |
|---|---|
| `tijden` | `["07:00", "11:00", "15:00", "19:00"]` |
| `linkedin_tijden` | elke tweede ronde (LinkedIn blokkeert bij te veel verzoeken) |
| `bundel_tijd` | `"08:00"` |
| `nacht_start` / `nacht_eind` | `"22:00"` / `"07:00"` (geen losse meldingen) |
| `home_zone` | `zone.home` |
| `dashboard_url` | `/vacature-monitor/0` |
| `map` | gegevensmap (zie boven) |
| `model` | `claude-sonnet-5-5` |

## Goed om te weten

- LinkedIn en Indeed staan scrapen officieel niet toe en kunnen het blokkeren. De app zoekt rustig en probeert geblokkeerde zoektermen later nog één keer, maar fouten bij het ophalen kunnen voorkomen. Die zie je onderaan het dashboard.
- Je cv blijft in je eigen Home Assistant. Alleen bij het maken van het profiel gaat de tekst eenmalig naar de Claude API.
