"""
Vacaturemonitor — AppDaemon-app voor Home Assistant

Zoekt een paar keer per dag vacatures op LinkedIn en Indeed, filtert en beoordeelt
ze op basis van een persoonlijk zoekprofiel, en stuurt meldingen naar je telefoon.
Het zoekprofiel kan de app zelf maken uit je cv (eenmalig, via de Claude API).

Stappen per ronde
  1. Ophalen: LinkedIn en Indeed via python-jobspy, per zoekterm uit profiel.json.
     Van nieuwe LinkedIn-vacatures haalt de app daarna zelf de volledige tekst op.
  2. Ontdubbelen: dezelfde functie bij dezelfde organisatie telt één keer.
  3. Harde filters (alleen duidelijke gevallen, liever te veel dan te weinig):
     junior, uitgesloten titels/organisaties, tekstregels, salaris, uren, reistijd.
     Weggefilterde vacatures blijven zichtbaar met de reden.
  4. Regelscore 0-100 (titel, kernbegrippen, organisatie, zwaarte, salaris, 👍/👎).
  5. Optioneel: AI-beoordeling per vacature via de Claude Message Batches API
     (ai_beoordeling: true in apps.yaml), met maandbudget.
  6. Meldingen: tophits direct (niet 's nachts), de rest in een bundel per dag.

Zoekprofiel uit je cv
  Zet je cv (pdf, docx of txt) in de map <gegevens>/cv/. Binnen 10 minuten maakt
  de app daar profiel.json van (Claude API-sleutel nodig, kost een paar cent).
  Optioneel: zet in dezelfde map een bestand wensen.txt met je wensen in gewone
  taal ("minimaal 36 uur, geen detachering, liefst in de energiesector").
  Heb je profiel.json al zelf aangepast, dan overschrijft de app het niet maar
  schrijft hij een voorstel naar profiel_voorstel.json.

Bediening
  * Event "vacatures_actie" (via script.vacatures_actie, ook voor niet-admins):
    data = {actie, data (JSON-tekst), user_id}
      feedback {id, oordeel: up|down|none}, nu, cv, herbeoordeel, test
  * Event "mobile_app_notification_action": VAC_UP_<id> / VAC_DOWN_<id>

Publiceert
  sensor.vacatures  state = aantal getoonde vacatures; attributen voor het dashboard.

Gegevensmap (standaard naast de apps-map: .../vacaturemonitor/)
  profiel.json           zoekprofiel (uit je cv, of zelf ingevuld)
  cv/                    hier zet je je cv en eventueel wensen.txt
  gegevens.json          opslag van de app
"""

import hashlib
import html as htmllib
import json
import math
import os
import random
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta

from appdaemon.plugins.hass import Hass

VERSIE = "2.0.0"
API_BASE = "https://api.anthropic.com/v1"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
GEO_UA = "HomeAssistant-vacaturemonitor/2.0 (prive gebruik)"

# Prijzen per miljoen tokens in USD (standaard; batch = helft)
PRIJZEN = {
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00, "cache_read": 0.10, "cache_write": 2.50},
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50, "cache_read": 0.01, "cache_write": 0.125},
}
USD_EUR = 0.92
BEWAAR_DAGEN = 45
NIEUW_DAGEN = 10
MAX_RECENT = 200
MAX_DASHBOARD = 300
MAX_GEZIEN = 20000
MAX_TEKST = 6000
MAX_CV = 30000
CV_EXT = (".pdf", ".docx", ".txt", ".md")
AGGREGATORS = ("jobster", "jobbird", "nationale vacaturebank", "werkzoeken", "jooble", "talent.com", "vacature.com",
               "jobat", "monsterboard", "careerjet", "werk.nl", "overheidzzp", "belgie vacature", "jobs in")

LIJST_VELDEN = ("zoektermen", "titels_kern", "titels_verwant", "titels_breed", "kernbegrippen",
                "zwaarte_woorden", "organisaties_uit", "uit_junior", "uit_titel")
STANDAARD = {
    "naam": "",
    "profiel": "",
    "organisaties": {},
    "uit_tekst_regels": [],
    "sporen": [{"id": "hoofd", "label": "Hoofdrichting"}],
    "min_salaris_max": 0,
    "salaris_bonus_vanaf": 0,
    "min_uren": 0,
    "max_reistijd_min": 120,
    "drempel_dashboard": 30,
    "drempel_top": 75,
}
STANDAARD_JUNIOR = ["junior", "trainee", "traineeship", "stagiair", "stage", "internship", "intern",
                    "afstudeer", "werkstudent", "starter", "young professional", "graduate"]


def _now():
    return datetime.now()


def _iso():
    return _now().isoformat(timespec="seconds")


def _norm(s):
    s = (s or "").lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\b(m/v/x|m/v|v/m|m/f/x|m/f|m/w/d|h/f)\b", " ", s)
    s = re.sub(r"[^a-z0-9à-ÿ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _woord_re(woorden, heel=False):
    """Regex die een woord vindt aan het begin van een woord (of als heel woord)."""
    delen = [re.escape(str(w).strip().lower()) for w in woorden or [] if w and str(w).strip()]
    if not delen:
        return None
    eind = r"(?![a-z0-9à-ÿ])" if heel else ""
    return re.compile(r"(?<![a-z0-9à-ÿ])(?:" + "|".join(sorted(delen, key=len, reverse=True)) + ")" + eind)


def _hash(tekst):
    return hashlib.sha1((tekst or "").encode("utf-8")).hexdigest()


class Vacaturemonitor(Hass):

    # ------------------------------------------------------------------ opstarten

    def initialize(self):
        self.here = os.path.dirname(os.path.abspath(__file__))
        self.map = self.args.get("map") or self._standaard_map()
        self.cv_map = os.path.join(self.map, "cv")
        os.makedirs(self.cv_map, exist_ok=True)
        self.data_file = os.path.join(self.map, "gegevens.json")
        self.config_file = os.path.join(self.map, "profiel.json")
        self.voorstel_file = os.path.join(self.map, "profiel_voorstel.json")
        self.sensor = self.args.get("sensor", "sensor.vacatures")
        self.tijden = [str(t) for t in self.args.get("tijden", ["07:00", "11:00", "15:00", "19:00"])]
        # LinkedIn blokkeert (429) bij te veel verzoeken: alleen in deze rondes ook LinkedIn.
        # Elke ronde kijkt 30 uur terug, dus twee LinkedIn-rondes per dag missen niets.
        self.linkedin_tijden = [str(t) for t in self.args.get("linkedin_tijden", self.tijden[::2])]
        self.herkansing_wacht = int(self.args.get("herkansing_wacht_s", 300))
        self.bundel_tijd = str(self.args.get("bundel_tijd", "08:00"))
        self.nacht_start = str(self.args.get("nacht_start", "22:00"))
        self.nacht_eind = str(self.args.get("nacht_eind", "07:00"))
        self.dashboard = self.args.get("dashboard_url", "/vacature-monitor/0")
        self.home_zone = self.args.get("home_zone", "zone.home")
        self.personen = self.args.get("personen", {}) or {}
        self.model = self.args.get("model", "claude-sonnet-5-5")
        self.model_zuinig = self.args.get("model_zuinig", "claude-haiku-5-5")
        self.ai_aan = bool(self.args.get("ai_beoordeling", False))
        self.budget = float(self.args.get("budget_eur", 10))
        self.per_term = int(self.args.get("resultaten_per_term", 40))
        self.uren_terug = int(self.args.get("uren_terug", 30))

        self.lock = threading.RLock()
        self._stop = False
        self.bezig = False
        self.cv_bezig = False
        self.queue = []
        self.ronde_stats = {}
        self.cfg = self._laad_config()

        self.listen_event(self.on_actie, "vacatures_actie")
        self.listen_event(self.on_notif_action, "mobile_app_notification_action")

        for t in self.tijden:
            self.run_daily(self.ronde, f"{t}:00", linkedin=(t in self.linkedin_tijden))
        self.run_daily(self.bundel, f"{self.bundel_tijd}:00")
        self.run_every(self.ensure_published, "now+300", 300)
        self.run_every(self.check_cv, "now+20", 600)

        self.kaart = self._installeer_kaart()

        store = self._load()
        if store.get("batch"):
            self.run_in(self.check_batch, 60)
        if not store.get("eerste_ronde_gedaan") and self._heeft_profiel():
            self.run_in(self.ronde, 90)
        self.publish(store, status="Gestart" if self._heeft_profiel() else self._uitleg_geen_profiel())
        self.log(f"Vacaturemonitor {VERSIE} actief | gegevens: {self.map} | {len(self.cfg['zoektermen'])} zoektermen | "
                 f"AI-beoordeling: {'aan' if self._ai_actief() else 'uit'} | API-sleutel: {'ja' if self._api_key() else 'nee'}")

    def terminate(self):
        self._stop = True

    def _standaard_map(self):
        """Gegevens buiten de app-map, zodat een update via HACS ze niet weggooit."""
        d = self.here
        while True:
            if os.path.basename(d) == "apps":
                return os.path.join(os.path.dirname(d), "vacaturemonitor")
            p = os.path.dirname(d)
            if p == d:
                return os.path.join(self.here, "gegevens")
            d = p

    def _installeer_kaart(self):
        """Zet vacature-card.js in de www-map van Home Assistant (als die vanuit AppDaemon bereikbaar is)."""
        bron = os.path.join(self.here, "vacature-card.js")
        if not os.path.exists(bron):
            return None
        kandidaten = []
        if self.args.get("ha_config_map"):
            kandidaten.append(self.args["ha_config_map"])
        kandidaten.append("/homeassistant")
        d = self.here
        while os.path.dirname(d) != d:
            d = os.path.dirname(d)
            kandidaten.append(d)
        for k in kandidaten:
            if not os.path.isfile(os.path.join(k, "configuration.yaml")):
                continue
            doel_map = os.path.join(k, "www", "vacaturemonitor")
            doel = os.path.join(doel_map, "vacature-card.js")
            try:
                os.makedirs(doel_map, exist_ok=True)
                with open(bron, "rb") as a:
                    nieuw = a.read()
                oud = open(doel, "rb").read() if os.path.exists(doel) else None
                if oud != nieuw:
                    shutil.copyfile(bron, doel)
                    self.log(f"vacature-card.js geplaatst in {doel_map}")
                return f"/local/vacaturemonitor/vacature-card.js?v={VERSIE}"
            except OSError as err:
                self.log(f"kaart niet te plaatsen in {doel_map}: {err}", level="WARNING")
        self.log("www-map van Home Assistant niet gevonden: kopieer vacature-card.js zelf naar "
                 "/config/www/vacaturemonitor/ (zie README)", level="WARNING")
        return None

    def _laad_config(self):
        cfg = {}
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, encoding="utf-8") as fh:
                    cfg = json.load(fh)
            except (OSError, ValueError) as err:
                self.log(f"profiel.json niet te lezen ({err}) — controleer de JSON", level="ERROR")
                cfg = {"_fout": str(err)}
        cfg = self._normaliseer(cfg)
        self.re_kern = _woord_re(cfg["titels_kern"])
        self.re_verwant = _woord_re(cfg["titels_verwant"])
        self.re_breed = _woord_re(cfg["titels_breed"])
        self.re_begrip = _woord_re(cfg["kernbegrippen"])
        self.re_zwaar = _woord_re(cfg["zwaarte_woorden"])
        self.re_junior = _woord_re(cfg["uit_junior"], heel=True)
        self.re_uit_titel = _woord_re(cfg["uit_titel"])
        self.re_medior = _woord_re(["medior"], heel=True)
        self.tekst_regels = []
        for r in cfg["uit_tekst_regels"]:
            self.tekst_regels.append((str(r.get("reden") or "uitgesloten onderwerp"), _woord_re(r.get("woorden")),
                                      max(1, int(r.get("min_treffers") or 2)), _woord_re(r.get("tenzij"))))
        self.sporen = [(s["id"], _woord_re(s.get("woorden"))) for s in cfg["sporen"]]
        return cfg

    @staticmethod
    def _normaliseer(cfg):
        """Ontbrekende of verkeerde velden aanvullen, zodat een (AI-)profiel nooit de app laat crashen."""
        cfg = dict(cfg or {})
        for k in LIJST_VELDEN:
            v = cfg.get(k)
            cfg[k] = [str(x) for x in v if isinstance(x, (str, int, float)) and str(x).strip()] if isinstance(v, list) else []
        if not cfg["uit_junior"]:
            cfg["uit_junior"] = list(STANDAARD_JUNIOR)
        for k, v in STANDAARD.items():
            if k not in cfg or cfg[k] is None:
                cfg[k] = json.loads(json.dumps(v))
        if not isinstance(cfg["organisaties"], dict):
            cfg["organisaties"] = {}
        cfg["organisaties"] = {str(k): [str(a) for a in (v if isinstance(v, list) else [v]) if a]
                               for k, v in cfg["organisaties"].items()}
        regels = cfg["uit_tekst_regels"] if isinstance(cfg["uit_tekst_regels"], list) else []
        cfg["uit_tekst_regels"] = [r for r in regels if isinstance(r, dict) and r.get("woorden")]
        sporen = [s for s in (cfg["sporen"] if isinstance(cfg["sporen"], list) else [])
                  if isinstance(s, dict) and s.get("id")]
        cfg["sporen"] = sporen or json.loads(json.dumps(STANDAARD["sporen"]))
        for k in ("min_salaris_max", "salaris_bonus_vanaf", "min_uren", "max_reistijd_min",
                  "drempel_dashboard", "drempel_top"):
            try:
                cfg[k] = int(float(cfg[k] or 0))
            except (TypeError, ValueError):
                cfg[k] = STANDAARD[k]
        if not cfg["max_reistijd_min"]:
            cfg["max_reistijd_min"] = 120
        return cfg

    def _heeft_profiel(self):
        return bool(self.cfg["zoektermen"])

    def _uitleg_geen_profiel(self):
        if self.cfg.get("_fout"):
            return f"⚠️ profiel.json bevat een fout: {self.cfg['_fout'][:120]}"
        if self._api_key():
            return "Nog geen zoekprofiel: zet je cv in de map cv/ (zie README) — het profiel wordt dan automatisch gemaakt."
        return "Nog geen zoekprofiel: vul profiel.json in, of zet een Claude API-sleutel in apps.yaml en je cv in de map cv/."

    def _api_key(self):
        sleutel = self.args.get("anthropic_api_key")
        return str(sleutel).strip() if sleutel else ""

    def _ai_actief(self):
        return self.ai_aan and bool(self._api_key())

    # ------------------------------------------------------------------ profiel uit cv

    def _cv_bestand(self):
        try:
            namen = [n for n in os.listdir(self.cv_map)
                     if n.lower().endswith(CV_EXT) and not n.startswith(".") and n.lower() != "wensen.txt"]
        except OSError:
            return None
        if not namen:
            return None
        return max((os.path.join(self.cv_map, n) for n in namen), key=os.path.getmtime)

    def _wensen(self):
        pad = os.path.join(self.cv_map, "wensen.txt")
        try:
            with open(pad, encoding="utf-8", errors="replace") as fh:
                return fh.read().strip()[:4000]
        except OSError:
            return ""

    def check_cv(self, **kwargs):
        """Elke 10 minuten: is er een nieuw of gewijzigd cv (of wensen.txt)? Dan een profiel maken."""
        pad = self._cv_bestand()
        if not pad:
            return
        sleutel = f"{os.path.basename(pad)}|{int(os.path.getmtime(pad))}|{_hash(self._wensen())[:8]}"
        store = self._load()
        if store.get("cv_verwerkt") == sleutel:
            return
        if not self._api_key():
            if store.get("cv_zonder_sleutel") != sleutel:
                with self.lock:
                    store = self._load()
                    store["cv_zonder_sleutel"] = sleutel
                    self._save(store)
                self._status("Cv gevonden, maar er staat geen Claude API-sleutel in apps.yaml — profiel.json zelf invullen kan ook.")
            return
        self.maak_profiel(sleutel)

    def maak_profiel(self, sleutel=None, geforceerd=False):
        with self.lock:
            if self.cv_bezig:
                return
            self.cv_bezig = True
        threading.Thread(target=self._maak_profiel_thread, args=(sleutel, geforceerd), daemon=True).start()

    def _maak_profiel_thread(self, sleutel, geforceerd):
        try:
            pad = self._cv_bestand()
            if not pad:
                self._status(f"Geen cv gevonden in {self.cv_map}")
                return
            key = self._api_key()
            if not key:
                self._status("Voor een profiel uit je cv is een Claude API-sleutel nodig (anthropic_api_key in apps.yaml).")
                return
            sleutel = sleutel or f"{os.path.basename(pad)}|{int(os.path.getmtime(pad))}|{_hash(self._wensen())[:8]}"
            self._status(f"Zoekprofiel maken uit {os.path.basename(pad)}…")
            tekst = self._cv_tekst(pad)
            if len(tekst.strip()) < 200:
                raise RuntimeError("uit het cv kwam (bijna) geen tekst — is het een gescande pdf? Sla het op als docx of txt.")
            antwoord, usage = self._vraag_profiel(tekst, self._wensen(), key)
            profiel = self._parse_json(antwoord)
            if not profiel or not profiel.get("zoektermen"):
                raise RuntimeError("het antwoord van Claude bevatte geen bruikbaar profiel")
            profiel = self._normaliseer(profiel)
            profiel = {"_uitleg": ("Zoekprofiel voor de vacaturemonitor, gemaakt uit "
                                   f"{os.path.basename(pad)} op {_now():%d-%m-%Y}. Pas gerust aan: de app leest dit "
                                   "bestand bij elke zoekronde opnieuw. Woorden zijn hoofdletterongevoelig en matchen "
                                   "op het begin van een woord."), **profiel}
            inhoud = json.dumps(profiel, ensure_ascii=False, indent=1)

            with self.lock:
                store = self._load()
                store.setdefault("kosten", {})
                maand = _now().strftime("%Y-%m")
                store["kosten"][maand] = round(self._kosten_maand(store) + self._kosten(self.model, usage, batch=False) * USD_EUR, 4)
                huidig = None
                if os.path.exists(self.config_file):
                    with open(self.config_file, encoding="utf-8") as fh:
                        huidig = fh.read()
                zelf_aangepast = huidig is not None and _hash(huidig) != store.get("profiel_hash_auto")
                if zelf_aangepast and not geforceerd:
                    self._schrijf(self.voorstel_file, inhoud)
                    melding = ("Je hebt profiel.json zelf aangepast, dus die is niet overschreven. "
                               "Het nieuwe voorstel staat in profiel_voorstel.json.")
                else:
                    if zelf_aangepast:
                        self._schrijf(self.config_file + ".backup", huidig)
                    self._schrijf(self.config_file, inhoud)
                    store["profiel_hash_auto"] = _hash(inhoud)
                    melding = (f"Zoekprofiel gemaakt met {len(profiel['zoektermen'])} zoektermen. "
                               "Bekijk en verfijn het gerust in profiel.json.")
                store["cv_verwerkt"] = sleutel
                store["profiel_info"] = {"cv": os.path.basename(pad), "op": _iso(), "melding": melding}
                self._save(store)
            self.cfg = self._laad_config()
            self._herbereken()
            self._status(melding)
            self._melding_iedereen("💼 Vacaturemonitor: zoekprofiel klaar", melding, tag="vac_profiel")
            self.log(melding)
            if not self._load().get("eerste_ronde_gedaan"):
                self.run_in(self.ronde, 5)
        except Exception as err:  # noqa: BLE001
            self.log(f"profiel uit cv mislukt: {err!r}", level="ERROR")
            with self.lock:
                store = self._load()
                if sleutel:
                    store["cv_verwerkt"] = sleutel  # niet elke 10 minuten opnieuw proberen
                store["profiel_info"] = {"cv": None, "op": _iso(), "melding": f"Mislukt: {str(err)[:200]}"}
                self._save(store)
            self._status(f"⚠️ Profiel uit cv mislukt: {str(err)[:160]}")
        finally:
            with self.lock:
                self.cv_bezig = False

    @staticmethod
    def _cv_tekst(pad):
        ext = os.path.splitext(pad)[1].lower()
        if ext == ".pdf":
            try:
                from pypdf import PdfReader  # pylint: disable=import-outside-toplevel
            except ImportError as err:
                raise RuntimeError("pypdf ontbreekt: voeg 'pypdf' toe aan python_packages van de AppDaemon-add-on, "
                                   "of zet je cv als docx of txt in de map") from err
            tekst = "\n".join((p.extract_text() or "") for p in PdfReader(pad).pages)
        elif ext == ".docx":
            with zipfile.ZipFile(pad) as z:
                xml = z.read("word/document.xml").decode("utf-8", "replace")
            xml = re.sub(r"</w:p>|<w:br/>|<w:tab/>", "\n", xml)
            tekst = htmllib.unescape(re.sub(r"<[^>]+>", "", xml))
        else:
            with open(pad, encoding="utf-8", errors="replace") as fh:
                tekst = fh.read()
        tekst = re.sub(r"[ \t]+", " ", tekst)
        return re.sub(r"\n\s*\n+", "\n", tekst).strip()[:MAX_CV]

    def _vraag_profiel(self, cv, wensen, key):
        voorbeeld = {
            "naam": "voornaam van de kandidaat",
            "profiel": "Een alinea van 120-200 woorden in de derde persoon: opleiding, jaren ervaring, huidige en "
                       "vorige functies, kerncompetenties, het niveau dat past (en indicatie salaris als dat uit de "
                       "wensen blijkt), welke soorten organisaties en welke richtingen interessant zijn, en wat "
                       "uitdrukkelijk NIET interessant is.",
            "zoektermen": ["20-30 korte zoektermen (1-4 woorden) zoals een recruiter ze in LinkedIn/Indeed typt, "
                           "Nederlands én Engels, inclusief synoniemen en verwante functies"],
            "titels_kern": ["functietitels die precies passen (+40 punten)"],
            "titels_verwant": ["functietitels die goed kunnen passen (+25)"],
            "titels_breed": ["algemene woorden in titels die mogelijk passen, zoals adviseur, manager (+10)"],
            "kernbegrippen": ["20-35 vakbegrippen die in een passende vacaturetekst voorkomen (+5 per stuk, max 30)"],
            "zwaarte_woorden": ["woorden in titels die het juiste niveau aangeven, bijv. senior, lead, manager"],
            "organisaties": {"Weergavenaam": ["kleine letters", "aliassen zoals ze in de bedrijfsnaam staan"]},
            "organisaties_uit": ["organisaties die uitdrukkelijk niet gewenst zijn (meestal leeg)"],
            "uit_junior": ["woorden die op een te laag niveau wijzen"],
            "uit_titel": ["woorden in titels die zeker niet passen (ander vak, uitvoerend, sales e.d.)"],
            "uit_tekst_regels": [{"reden": "korte reden", "woorden": ["begrippen"], "min_treffers": 2,
                                  "tenzij": ["begrippen die de vacature toch relevant maken"]}],
            "sporen": [{"id": "hoofd", "label": "Korte naam hoofdrichting"},
                       {"id": "korte_id", "label": "Tweede richting (alleen als die er duidelijk is)",
                        "woorden": ["woorden in titel/organisatie die op deze richting wijzen"]}],
            "min_salaris_max": 0,
            "salaris_bonus_vanaf": 0,
            "min_uren": 32,
            "max_reistijd_min": 120,
            "drempel_dashboard": 30,
            "drempel_top": 75,
        }
        systeem = (
            "Je maakt een zoekprofiel voor een vacaturemonitor in Nederland. De monitor zoekt op LinkedIn en Indeed "
            "met de zoektermen, en scoort vacatures met eenvoudige woordregels (woorden matchen hoofdletterongevoelig "
            "op het begin van een woord). Het doel is vooral GEEN passende vacature te missen: wees ruim met "
            "synoniemen en verwante functietitels (Nederlands en Engels), maar houd de uitsluitlijsten (uit_titel, "
            "uit_tekst_regels) streng beperkt tot duidelijke gevallen.\n\n"
            "Leid het niveau af uit het cv: iemand met veel ervaring krijgt geen junior/medior-functies; past bij "
            "een starter wel junior, laat uit_junior dan alleen stage/internship bevatten.\n"
            "Getallen: min_salaris_max = laagste bruto maandsalaris (maximum van de schaal) dat nog interessant is, "
            "0 als onbekend. salaris_bonus_vanaf = maandsalaris vanaf waar een vacature extra punten krijgt, 0 als "
            "onbekend. min_uren = minimaal aantal uren per week (0 als onbekend). Neem de wensen van de kandidaat "
            "voor die getallen over als ze genoemd zijn; schat ze anders voorzichtig of zet 0.\n"
            "Organisaties: 15-40 organisaties in Nederland waar deze kandidaat logisch zou passen.\n\n"
            "Geef ALLEEN één JSON-object terug, zonder uitleg of markdown eromheen, met precies deze velden "
            "(de waarden hieronder beschrijven wat erin moet):\n" + json.dumps(voorbeeld, ensure_ascii=False, indent=1)
        )
        vraag = "CV van de kandidaat:\n\n" + cv
        if wensen:
            vraag += "\n\nWensen van de kandidaat zelf (gaan voor op wat je uit het cv afleidt):\n\n" + wensen
        res = self._api("POST", "/messages", {
            "model": self.model, "max_tokens": 8000, "system": systeem,
            "messages": [{"role": "user", "content": vraag}],
        }, key, timeout=240)
        tekst = "".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")
        return tekst, res.get("usage") or {}

    @staticmethod
    def _parse_json(tekst):
        tekst = tekst or ""
        begin, eind = tekst.find("{"), tekst.rfind("}")
        if begin < 0 or eind <= begin:
            return None
        try:
            return json.loads(tekst[begin:eind + 1])
        except ValueError:
            return None

    @staticmethod
    def _schrijf(pad, inhoud):
        tmp = pad + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(inhoud)
        os.replace(tmp, pad)

    def _herbereken(self):
        """Na een nieuw profiel: regelscore en spoor van bestaande vacatures opnieuw berekenen."""
        with self.lock:
            store = self._load()
            for v in store["vac"].values():
                if v.get("status") == "klaar" and v.get("ai_score") is None:
                    v["regel_score"], v["spoor"] = self._regelscore(v, v.get("_tekst") or "", store)
            self._save(store)
            self.publish(store)

    # ------------------------------------------------------------------ ronde

    def ronde(self, **kwargs):
        with self.lock:
            if self.bezig:
                self.log("ronde overgeslagen: vorige ronde loopt nog")
                return
            self.cfg = self._laad_config()
            if not self._heeft_profiel():
                self.publish(status=self._uitleg_geen_profiel())
                return
            self.bezig = True
            store = self._load()
            eerste = not store.get("eerste_ronde_gedaan")
            uren = 72 if eerste else self.uren_terug
            sites = ("indeed", "linkedin") if kwargs.get("linkedin", True) else ("indeed",)
            self.queue = [(site, term, uren) for term in self.cfg["zoektermen"] for site in sites]
            random.shuffle(self.queue)
            self.ronde_stats = {"start": _iso(), "indeed": 0, "linkedin": 0, "fouten": [], "nieuw": 0}
        self._status(f"Zoeken… (0/{len(self.queue)})")
        threading.Thread(target=self._ronde_thread, daemon=True).start()

    def _ronde_thread(self):
        try:
            totaal = len(self.queue)
            opnieuw = []
            for i, (site, term, uren) in enumerate(list(self.queue), 1):
                if self._stop:
                    return
                try:
                    jobs = self.zoek(site, term, uren)
                    self.ronde_stats[site] += len(jobs)
                    self.ronde_stats["nieuw"] += self.verwerk(jobs, term)
                except Exception as err:  # noqa: BLE001 — één zoekterm mag de ronde niet stoppen
                    tekst = f"{site} '{term}': {str(err)[:160]}"
                    self.ronde_stats["fouten"].append(tekst)
                    self.log(tekst, level="WARNING")
                    if site == "linkedin" and "429" in str(err):
                        opnieuw.append((site, term, uren, tekst))
                if i % 4 == 0:
                    self._status(f"Zoeken… ({i}/{totaal}, {self.ronde_stats['nieuw']} nieuw)")
                time.sleep(random.uniform(4, 9) if site == "linkedin" else random.uniform(2, 5))
            self.queue = []
            if opnieuw and not self._stop:
                self._herkansing(opnieuw)
            if self._stop:
                return
        except Exception as err:  # noqa: BLE001
            self.log(f"ronde mislukt: {err!r}", level="ERROR")
            with self.lock:
                self.bezig = False
            self._status(f"⚠️ Ronde mislukt: {str(err)[:160]}")
            return
        self._na_ophalen_thread()

    def _herkansing(self, items):
        """Door LinkedIn geblokkeerde zoektermen na een pauze nog één keer proberen."""
        self._status(f"LinkedIn blokkeerde {len(items)} zoekterm(en); herkansing over {self.herkansing_wacht // 60} min…")
        for _ in range(self.herkansing_wacht):
            if self._stop:
                return
            time.sleep(1)
        gelukt = 0
        for n, (site, term, uren, tekst) in enumerate(items):
            if self._stop:
                return
            if n:
                time.sleep(random.uniform(10, 20))
            try:
                jobs = self.zoek(site, term, uren)
                self.ronde_stats[site] += len(jobs)
                self.ronde_stats["nieuw"] += self.verwerk(jobs, term)
                if tekst in self.ronde_stats["fouten"]:
                    self.ronde_stats["fouten"].remove(tekst)
                gelukt += 1
            except Exception as err:  # noqa: BLE001
                self.log(f"herkansing {site} '{term}': {str(err)[:160]}", level="WARNING")
        self.log(f"herkansing LinkedIn: {gelukt}/{len(items)} gelukt")

    def zoek(self, site, term, uren):
        try:
            from jobspy import scrape_jobs  # pylint: disable=import-outside-toplevel
        except ImportError as err:
            raise RuntimeError("python-jobspy ontbreekt: voeg het toe aan python_packages van de AppDaemon-add-on") from err
        kw = dict(site_name=[site], search_term=term, results_wanted=self.per_term,
                  hours_old=uren, description_format="markdown", verbose=0)
        if site == "indeed":
            kw["country_indeed"] = "netherlands"
        else:
            kw["location"] = "Netherlands"
        df = scrape_jobs(**kw)
        fouten = (getattr(df, "attrs", {}) or {}).get("errors") or {}
        if fouten and df.empty:
            raise RuntimeError("; ".join(f"{k}: {v}" for k, v in fouten.items()))
        rijen = []
        for rec in df.to_dict(orient="records"):
            rijen.append({k: (None if (isinstance(v, float) and math.isnan(v)) else v) for k, v in rec.items()})
        return rijen

    # ------------------------------------------------------------------ verwerken

    @staticmethod
    def _titel_sleutel(titel):
        return _norm(re.sub(r"\s+[-–|]\s+[\w.]+\.(?:com|nl)\s*$", "", titel or ""))

    def verwerk(self, jobs, term):
        nieuw = 0
        with self.lock:
            store = self._load()
            gezien = store["gezien"]
            for j in jobs:
                site = j.get("site") or "?"
                bron_id = f"{site}:{j.get('id') or j.get('job_url')}"
                titel = (j.get("title") or "").strip()
                org = (j.get("company") or "").strip()
                if not titel:
                    continue
                titel_n = self._titel_sleutel(titel)
                dup = hashlib.sha1(f"{titel_n}|{_norm(org)}".encode()).hexdigest()[:12]
                if bron_id in gezien:
                    continue
                gezien[bron_id] = int(time.time())
                bestaand = store["vac"].get(dup)
                if not bestaand and any(a in org.lower() for a in AGGREGATORS):
                    bestaand = next((x for x in store["vac"].values()
                                     if self._titel_sleutel(x["titel"]) == titel_n), None)
                if bestaand:
                    if site not in bestaand["bronnen"]:
                        bestaand["bronnen"].append(site)
                        bestaand.setdefault("urls", {})[site] = j.get("job_url")
                        if not bestaand.get("_tekst") and j.get("description") and bestaand.get("ai_score") is None:
                            bestaand["_tekst"] = str(j["description"])[:MAX_TEKST]
                    continue
                store["vac"][dup] = {
                    "id": dup,
                    "titel": titel,
                    "org": org,
                    "plaats": str(j.get("location") or "").strip(),
                    "url": j.get("job_url_direct") or j.get("job_url"),
                    "urls": {site: j.get("job_url")},
                    "bronnen": [site],
                    "term": term,
                    "datum": str(j.get("date_posted") or "")[:10],
                    "gevonden_op": _iso(),
                    "sal_min": j.get("min_amount"),
                    "sal_max": j.get("max_amount"),
                    "sal_int": j.get("interval"),
                    "remote": j.get("work_from_home_type") or ("remote" if j.get("is_remote") else None),
                    "_tekst": str(j.get("description") or "")[:MAX_TEKST],
                    "_linkedin_id": str(j.get("id") or "").replace("li-", "") if site == "linkedin" else None,
                    "status": "nieuw",
                }
                nieuw += 1
            self._save(store)
        return nieuw

    def _na_ophalen_thread(self):
        try:
            self._status("Teksten aanvullen en filteren…")
            self.vul_teksten_aan()
            if self._stop:
                return
            self.filter_en_score()
            if self._stop:
                return
            with self.lock:
                store = self._load()
                store["eerste_ronde_gedaan"] = True
                stats = dict(self.ronde_stats, eind=_iso())
                store["laatste_ronde"] = stats
                store["gezien"] = self._prune(store["gezien"])
                self._opruimen(store)
                self._save(store)
            self.start_batch()
            self.meld_top()
            fout = f", {len(stats['fouten'])} fout(en)" if stats["fouten"] else ""
            self._status(f"Laatste ronde {_now().strftime('%H:%M')}: {stats['nieuw']} nieuw{fout}")
            self.log(f"ronde klaar: indeed {stats['indeed']}, linkedin {stats['linkedin']}, "
                     f"nieuw {stats['nieuw']}, fouten {len(stats['fouten'])}")
        except Exception as err:  # noqa: BLE001
            self.log(f"verwerken na ophalen mislukt: {err!r}", level="ERROR")
            self._status(f"⚠️ Fout na ophalen: {err}")
        finally:
            with self.lock:
                self.bezig = False

    def vul_teksten_aan(self):
        """Haal de volledige tekst op van nieuwe LinkedIn-vacatures (de zoekresultaten bevatten die niet)."""
        with self.lock:
            store = self._load()
            todo = [(v["id"], v["_linkedin_id"]) for v in store["vac"].values()
                    if v.get("status") == "nieuw" and not v.get("_tekst") and v.get("_linkedin_id")
                    and not self._titel_uit(v)]
        buffer = {}

        def opslaan():
            with self.lock:
                st = self._load()
                for bid, (tekst, extra) in buffer.items():
                    v = st["vac"].get(bid)
                    if v:
                        v["_tekst"] = tekst[:MAX_TEKST]
                        v.update({k: val for k, val in extra.items() if val})
                self._save(st)
            buffer.clear()

        for i, (vid, lid) in enumerate(todo):
            if self._stop:
                break
            if i:
                time.sleep(random.uniform(2.5, 5.5))
            if i % 20 == 0:
                self._status(f"LinkedIn-teksten ophalen… ({i}/{len(todo)})")
            tekst, extra = self._linkedin_tekst(lid)
            if tekst is not None:
                buffer[vid] = (tekst, extra)
            if len(buffer) >= 15:
                opslaan()
        if buffer:
            opslaan()

    def _linkedin_tekst(self, lid):
        url = f"https://www.linkedin.com/jobs/view/{lid}"
        try:
            html = self._get(url, headers={"User-Agent": UA, "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8"})
        except Exception as err:  # noqa: BLE001
            self.log(f"linkedin tekst {lid}: {err}", level="DEBUG")
            return None, {}
        m = re.search(r'class="show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>', html, re.S)
        tekst = self._html_tekst(m.group(1)) if m else ""
        extra = {}
        m2 = re.search(r'class="compensation__salary[^"]*"[^>]*>(.*?)</div>', html, re.S)
        if m2:
            extra["sal_txt"] = self._html_tekst(m2.group(1))[:80]
        m3 = re.search(r"Seniority level\s*</h3>\s*<span[^>]*>(.*?)</span>", html, re.S)
        if m3:
            extra["niveau_li"] = self._html_tekst(m3.group(1))[:40]
        return tekst, extra

    @staticmethod
    def _html_tekst(html):
        html = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", html, flags=re.I)
        html = re.sub(r"<li[^>]*>", "• ", html, flags=re.I)
        tekst = htmllib.unescape(re.sub(r"<[^>]+>", " ", html))
        tekst = re.sub(r"[ \t]+", " ", tekst)
        return re.sub(r"\n\s*\n+", "\n", tekst).strip()

    # ------------------------------------------------------------------ filters en score

    def _titel_uit(self, v):
        t = f" {v.get('titel', '').lower()} "
        if self.re_junior and self.re_junior.search(t):
            return "junior/stage"
        m = self.re_uit_titel.search(t) if self.re_uit_titel else None
        if m:
            return f"titel bevat '{m.group(0)}'"
        org = f" {v.get('org', '').lower()} "
        for o in self.cfg["organisaties_uit"]:
            if o and o.lower() in org:
                return f"organisatie {v.get('org')}"
        return None

    def filter_en_score(self):
        with self.lock:
            store = self._load()
            nieuw = [v for v in store["vac"].values() if v.get("status") == "nieuw"]
        for plaats in {v["plaats"] for v in nieuw if v.get("plaats")}:
            if self._stop:
                return
            self._reistijd(plaats)
        ai = self._ai_actief()
        with self.lock:
            store = self._load()
            for v in store["vac"].values():
                if v.get("status") != "nieuw":
                    continue
                tekst = v.get("_tekst") or ""
                reis = store["reis"].get(self._plaats_sleutel(v.get("plaats"))) or {}
                v["reistijd"], v["km"] = reis.get("min"), reis.get("km")
                v.update(self._salaris(v, tekst))
                v["uren"] = self._uren(tekst)
                reden = self._hard_filter(v, tekst)
                v["regel_score"], v["spoor"] = self._regelscore(v, tekst, store)
                if reden:
                    v["status"] = "uit"
                    v["reden"] = reden
                    v.pop("_tekst", None)
                else:
                    v["status"] = "te_beoordelen" if ai else "klaar"
                    if v["status"] == "klaar":
                        self._markeer_meldbaar(store, v)
            self._save(store)

    def _hard_filter(self, v, tekst):
        reden = self._titel_uit(v)
        if reden:
            return reden
        low = f"{v.get('titel', '')}\n{tekst}".lower()
        for naam, re_woord, minimum, re_tenzij in self.tekst_regels:
            if not re_woord:
                continue
            treffers = len({m.group(0) for m in re_woord.finditer(low)})
            if treffers >= minimum and not (re_tenzij and re_tenzij.search(low)):
                return naam
        smax = v.get("sal_max_maand")
        if smax and self.cfg["min_salaris_max"] and smax < self.cfg["min_salaris_max"]:
            return f"max. salaris € {smax:,.0f}".replace(",", ".")
        uren = v.get("uren")
        if uren and self.cfg["min_uren"] and uren < self.cfg["min_uren"]:
            return f"max. {uren} uur per week"
        rt = v.get("reistijd")
        if rt and rt > self.cfg["max_reistijd_min"]:
            return f"reistijd {rt} min"
        return None

    def _regelscore(self, v, tekst, store):
        t = f" {v.get('titel', '').lower()} "
        low = tekst.lower()
        score = 0
        kern = bool(self.re_kern and self.re_kern.search(t))
        if kern:
            score += 40
        elif self.re_verwant and self.re_verwant.search(t):
            score += 25
        elif self.re_breed and self.re_breed.search(t):
            score += 10
        if self.re_begrip:
            begrippen = {m.group(0) for m in self.re_begrip.finditer(low + t)}
            score += min(30, 5 * len(begrippen))
        if self._doelorg(v.get("org")):
            score += 15
        if self.re_zwaar and self.re_zwaar.search(t):
            score += 10
        bonus = self.cfg["salaris_bonus_vanaf"]
        smax, smin = v.get("sal_max_maand"), v.get("sal_min_maand")
        if bonus and ((smax and smax >= bonus) or (smin and smin >= bonus - 500)):
            score += 10
        if "junior" in (w.lower() for w in self.cfg["uit_junior"]) and self.re_medior.search(t + low[:400]):
            score -= 10  # alleen als junior ongewenst is, is medior een minpunt
        gew = store.get("gewichten") or {}
        fb = sum(gew.get(w, 0) for w in set(_norm(v.get("titel")).split()))
        score += max(-20, min(20, fb))
        score = max(0, min(100, int(round(score))))
        spoor = self.sporen[0][0]
        if not kern:
            org = (v.get("org") or "").lower()
            for sid, re_s in self.sporen[1:]:
                if re_s and re_s.search(t + " " + org):
                    spoor = sid
                    break
        return score, spoor

    def _doelorg(self, org):
        o = f" {(org or '').lower()} "
        for naam, aliassen in self.cfg["organisaties"].items():
            for a in aliassen:
                if a and a.lower() in o:
                    return naam
        return None

    def _salaris(self, v, tekst):
        """Geef sal_min_maand/sal_max_maand/sal_txt. Jaarbedragen /12, uurtarieven (zzp) niet als grens."""
        lo, hi, intv = v.get("sal_min"), v.get("sal_max"), (v.get("sal_int") or "").lower()
        uit = {}
        if hi or lo:
            factor = {"yearly": 1 / 12, "monthly": 1, "weekly": 52 / 12, "daily": None, "hourly": None}.get(intv, 1)
            if factor:
                uit["sal_min_maand"] = round(lo * factor) if lo else None
                uit["sal_max_maand"] = round(hi * factor) if hi else None
        if not uit.get("sal_max_maand"):
            maand, jaar = [], []
            for m in re.finditer(r"€\s?(\d{1,3}(?:[.\s]\d{3})+|\d{4,6})(?:[,.]\d{2}|,-)?", tekst):
                ctx = tekst[max(0, m.start() - 90):m.end() + 60].lower()
                if not re.search(r"salaris|bruto|maandsalaris|salary|schaal|inschaling|per maand|p/m|p\.m\.", ctx):
                    continue
                if re.search(r"budget|vergoeding|bonus|opleiding|reiskosten|omzet|miljoen|investering|toelage|thuiswerk", ctx):
                    continue
                try:
                    b = int(re.sub(r"[.\s]", "", m.group(1)))
                except ValueError:
                    continue
                if 2000 <= b <= 15000:
                    maand.append(b)
                elif 25000 <= b <= 200000 and re.search(r"jaar|year|annual|annum", ctx):
                    jaar.append(round(b / 12))
            kand = maand or jaar
            if not kand and v.get("sal_txt"):
                for m in re.finditer(r"€\s?(\d{1,3}(?:[.\s]\d{3})+|\d{4,6})", v["sal_txt"]):
                    b = int(re.sub(r"[.\s]", "", m.group(1)))
                    if 2000 <= b <= 15000:
                        kand.append(b)
                    elif 25000 <= b <= 200000:
                        kand.append(round(b / 12))
            if kand:
                uit["sal_min_maand"] = min(kand)
                uit["sal_max_maand"] = max(kand)
        if uit.get("sal_max_maand"):
            a, b = uit.get("sal_min_maand"), uit["sal_max_maand"]
            eur = lambda x: f"€ {x:,.0f}".replace(",", ".")  # noqa: E731
            uit["sal_txt"] = f"{eur(a)} – {eur(b)}" if a and a != b else f"tot {eur(b)}"
        elif v.get("sal_txt"):
            uit["sal_txt"] = re.sub(r"\s+", " ", v["sal_txt"]).strip()
        return uit

    @staticmethod
    def _uren(tekst):
        low = tekst.lower()
        waarden = []
        for m in re.finditer(r"(\d{2})(?:\s*(?:-|–|tot|à|a|of)\s*(\d{2}))?\s*(?:uur|hours?|u\.)\s*"
                             r"(?:per week|p/w|p\.w\.|pw|/week|a week|per wk)", low):
            for g in m.groups():
                if g and 8 <= int(g) <= 40:
                    waarden.append(int(g))
        return max(waarden) if waarden else None

    # ------------------------------------------------------------------ reistijd

    @staticmethod
    def _plaats_sleutel(plaats):
        p = (plaats or "").split(",")[0].strip().lower()
        return re.sub(r"\s+(area|region|metropolitan area|en omgeving|e\.o\.)$", "", p)

    def _reistijd(self, plaats):
        key = self._plaats_sleutel(plaats)
        if not key or key in ("netherlands", "nederland", "the netherlands", "remote", "hybrid", "hybride"):
            return None
        with self.lock:
            store = self._load()
            if key in store["reis"]:
                return store["reis"][key].get("min")
        home = self._home()
        res = {"min": None, "km": None, "op": _iso()}
        try:
            q = urllib.parse.urlencode({"q": f"{key}, Nederland", "format": "json", "limit": 1, "countrycodes": "nl"})
            time.sleep(1.1)
            data = json.loads(self._get(f"https://nominatim.openstreetmap.org/search?{q}", headers={"User-Agent": GEO_UA}))
            if data and home:
                lat, lon = float(data[0]["lat"]), float(data[0]["lon"])
                route = json.loads(self._get(
                    f"https://router.project-osrm.org/route/v1/driving/{home[1]},{home[0]};{lon},{lat}?overview=false",
                    headers={"User-Agent": GEO_UA}))
                r = (route.get("routes") or [{}])[0]
                if r.get("duration") is not None:
                    res["min"] = int(round(r["duration"] / 60))
                    res["km"] = int(round(r["distance"] / 1000))
        except Exception as err:  # noqa: BLE001
            self.log(f"reistijd '{key}' niet bepaald: {err}", level="WARNING")
            return None
        with self.lock:
            store = self._load()
            store["reis"][key] = res
            self._save(store)
        return res["min"]

    def _home(self):
        if getattr(self, "_home_cache", None):
            return self._home_cache
        a = (self.get_state(self.home_zone, attribute="all") or {}).get("attributes", {})
        if "latitude" in a:
            self._home_cache = (float(a["latitude"]), float(a["longitude"]))
            return self._home_cache
        return None

    # ------------------------------------------------------------------ AI-beoordeling (optioneel, Claude batch)

    def _actief_model(self, store):
        kosten = self._kosten_maand(store)
        if kosten >= self.budget:
            return None
        if kosten >= 0.85 * self.budget:
            return self.model_zuinig
        return self.model

    @staticmethod
    def _kosten_maand(store):
        return float((store.get("kosten") or {}).get(_now().strftime("%Y-%m"), 0.0))

    def _systeem_prompt(self, store):
        fb = store.get("feedback") or {}
        goed = [store["vac"][i]["titel"] + " — " + store["vac"][i]["org"] for i, o in fb.items()
                if o == "up" and i in store["vac"]][-12:]
        slecht = [store["vac"][i]["titel"] + " — " + store["vac"][i]["org"] for i, o in fb.items()
                  if o == "down" and i in store["vac"]][-12:]
        voorbeelden = ""
        if goed:
            voorbeelden += "\n\nVacatures die de kandidaat goed vond:\n- " + "\n- ".join(goed)
        if slecht:
            voorbeelden += "\n\nVacatures die de kandidaat niet goed vond:\n- " + "\n- ".join(slecht)
        sporen = " | ".join(f'"{s["id"]}"' for s in self.cfg["sporen"]) + ' | "anders"'
        salaris = (f" Een salaris met een maximum vanaf circa EUR {self.cfg['min_salaris_max']:,} is acceptabel."
                   .replace(",", ".") if self.cfg["min_salaris_max"] else "")
        return (
            "Je beoordeelt vacatures voor één kandidaat. Lees de vacature inhoudelijk: kijk naar de taken, het "
            "niveau en de organisatie, niet alleen naar de titel. Het is belangrijk dat er geen passende vacature "
            "gemist wordt; twijfel je, geef dan een middenscore (40-60) in plaats van een lage score.\n\n"
            "Weging: inhoud en niveau van de rol bepalen de score. Salaris, uren, contractvorm en reisafstand zijn "
            "GEEN reden voor een lagere score: daar filtert de kandidaat zelf op." + salaris + "\n\n"
            "Profiel van de kandidaat:\n" + self.cfg["profiel"] + voorbeelden + "\n\n"
            "Geef ALLEEN een JSON-object terug, zonder uitleg eromheen, met deze velden:\n"
            '{"score": 0-100, "spoor": ' + sporen + ', '
            '"niveau": "junior" | "medior" | "senior" | "lead" | "manager" | "onbekend", '
            '"uitleg": "één korte Nederlandse zin van hooguit 25 woorden waarom het wel of niet past"}\n'
            "Richtlijn score: 80-100 sterke match op inhoud én niveau; 60-79 goede match met een kanttekening; "
            "40-59 mogelijk interessant; 0-39 past niet."
        )

    def start_batch(self):
        key = self._api_key()
        if not self._ai_actief():
            return
        with self.lock:
            store = self._load()
            if store.get("batch"):
                return
            model = self._actief_model(store)
            todo = [v for v in store["vac"].values() if v.get("status") == "te_beoordelen"]
            if not todo:
                return
            if not model:
                for v in todo:
                    v["status"] = "klaar"
                    self._markeer_meldbaar(store, v)
                self._save(store)
                self._melding_iedereen("💶 Vacaturemonitor: AI-budget op",
                                       f"Het budget van € {self.budget:.0f} voor deze maand is bereikt. "
                                       "Tot de 1e telt alleen de regelscore.", tag="vac_budget")
                return
            systeem = self._systeem_prompt(store)
            reqs = []
            for v in todo[:500]:
                inhoud = (f"Functie: {v['titel']}\nOrganisatie: {v['org']}\nPlaats: {v.get('plaats') or '?'}\n"
                          f"Salaris: {v.get('sal_txt') or 'niet vermeld'}\nUren: {v.get('uren') or 'niet vermeld'}\n\n"
                          f"Vacaturetekst:\n{(v.get('_tekst') or '(geen tekst — beoordeel op titel en organisatie)')[:MAX_TEKST]}")
                reqs.append({"custom_id": v["id"], "params": {
                    "model": model, "max_tokens": 400,
                    "system": [{"type": "text", "text": systeem, "cache_control": {"type": "ephemeral"}}],
                    "messages": [{"role": "user", "content": inhoud}],
                }})
        try:
            res = self._api("POST", "/messages/batches", {"requests": reqs}, key)
        except Exception as err:  # noqa: BLE001
            self.log(f"batch starten mislukt: {err}", level="ERROR")
            blijvend = bool(re.search(r"Claude API 4\d\d", str(err)))
            with self.lock:
                store = self._load()
                store["ai_fout"] = {"tekst": str(err)[:300], "op": _iso()}
                if blijvend:
                    for r in reqs:
                        v = store["vac"].get(r["custom_id"])
                        if v and v.get("status") == "te_beoordelen":
                            v["status"] = "klaar"
                            self._markeer_meldbaar(store, v)
                self._save(store)
            return
        with self.lock:
            store = self._load()
            store["batch"] = {"id": res.get("id"), "model": model, "sinds": _iso(), "aantal": len(reqs)}
            store.pop("ai_fout", None)
            for r in reqs:
                v = store["vac"].get(r["custom_id"])
                if v:
                    v["status"] = "bij_ai"
            self._save(store)
        self.log(f"AI-batch {res.get('id')} gestart: {len(reqs)} vacature(s) met {model}")
        self.run_in(self.check_batch, 120)

    def check_batch(self, **kwargs):
        threading.Thread(target=self._check_batch_thread, daemon=True).start()

    def _check_batch_thread(self):
        key = self._api_key()
        with self.lock:
            store = self._load()
            batch = store.get("batch")
        if not batch or not key:
            return
        try:
            info = self._api("GET", f"/messages/batches/{batch['id']}", None, key)
        except Exception as err:  # noqa: BLE001
            self.log(f"batch-status opvragen mislukt: {err}", level="WARNING")
            self.run_in(self.check_batch, 300)
            return
        if info.get("processing_status") != "ended":
            self.run_in(self.check_batch, 180)
            return
        try:
            raw = self._get(info["results_url"], headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
        except Exception as err:  # noqa: BLE001
            self.log(f"batch-resultaten ophalen mislukt: {err}", level="WARNING")
            self.run_in(self.check_batch, 300)
            return
        sporen = {s["id"] for s in self.cfg["sporen"]} | {"anders"}
        kosten = 0.0
        with self.lock:
            store = self._load()
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                v = store["vac"].get(r.get("custom_id"))
                result = r.get("result") or {}
                if result.get("type") == "succeeded":
                    msg = result.get("message") or {}
                    kosten += self._kosten(msg.get("model") or batch["model"], msg.get("usage") or {})
                    tekst = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")
                    oordeel = self._parse_oordeel(tekst)
                    if v and oordeel:
                        v["ai_score"] = oordeel["score"]
                        v["ai_uitleg"] = str(oordeel.get("uitleg", ""))[:220]
                        v["niveau"] = oordeel.get("niveau")
                        if oordeel.get("spoor") in sporen:
                            v["spoor"] = oordeel["spoor"]
                        v["ai_model"] = batch["model"]
                if v and v.get("status") == "bij_ai":
                    v["status"] = "klaar"
                    self._markeer_meldbaar(store, v)
            for v in store["vac"].values():
                if v.get("status") == "bij_ai":
                    v["status"] = "klaar"
                    self._markeer_meldbaar(store, v)
            maand = _now().strftime("%Y-%m")
            store.setdefault("kosten", {})[maand] = round(self._kosten_maand(store) + kosten * USD_EUR, 4)
            store["batch"] = None
            self._save(store)
        self.log(f"AI-batch klaar: {batch['aantal']} beoordeeld, kosten € {kosten * USD_EUR:.3f}")
        self.publish()
        self.meld_top()
        self.start_batch()

    @staticmethod
    def _parse_oordeel(tekst):
        tekst = tekst or ""
        m = re.search(r"\{.*\}", tekst, re.S)
        if m:
            try:
                d = json.loads(m.group(0))
                d["score"] = max(0, min(100, int(round(float(d.get("score", 0))))))
                return d
            except (ValueError, TypeError):
                pass
        ms = re.search(r'"score"\s*:\s*(\d+(?:\.\d+)?)', tekst)
        if not ms:
            return None
        d = {"score": max(0, min(100, int(round(float(ms.group(1))))))}
        for veld in ("spoor", "niveau", "uitleg"):
            mv = re.search(r'"%s"\s*:\s*"([^"]*)' % veld, tekst)
            if mv:
                d[veld] = mv.group(1).strip()
        return d

    @staticmethod
    def _kosten(model, usage, batch=True):
        p = PRIJZEN.get(model) or next((v for k, v in PRIJZEN.items() if k in str(model)), PRIJZEN["claude-sonnet-5-5"])
        usd = (usage.get("input_tokens", 0) * p["in"] + usage.get("output_tokens", 0) * p["out"]
               + usage.get("cache_read_input_tokens", 0) * p["cache_read"]
               + usage.get("cache_creation_input_tokens", 0) * p["cache_write"]) / 1e6
        return usd * (0.5 if batch else 1.0)

    @staticmethod
    def _api(method, path, body, key, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API_BASE + path, data=data, method=method, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"Claude API {err.code}: {detail}") from err

    # ------------------------------------------------------------------ meldingen

    @staticmethod
    def _score(v):
        return v["ai_score"] if v.get("ai_score") is not None else v.get("regel_score", 0)

    def _markeer_meldbaar(self, store, v):
        if v.get("feedback") == "down":
            return None
        s = self._score(v)
        drempel_top = self.cfg["drempel_top"] if v.get("ai_score") is not None else max(60, self.cfg["drempel_top"] - 5)
        if s >= drempel_top:
            v["meld"] = "top"
            return "top"
        if s >= self.cfg["drempel_dashboard"]:
            v["meld"] = "bundel"
            return "bundel"
        return None

    def meld_top(self):
        with self.lock:
            store = self._load()
            items = [v for v in store["vac"].values() if v.get("meld") == "top" and not v.get("gemeld")]
            if not items or self._is_nacht():
                return
            for v in items:
                v["gemeld"] = _iso()
            self._save(store)
        if len(items) > 4:
            self._stuur_bundel(items, f"⭐ {len(items)} nieuwe topvacatures")
            return
        for v in items:
            self._stuur_los(v)

    def bundel(self, **kwargs):
        with self.lock:
            store = self._load()
            items = [v for v in store["vac"].values()
                     if v.get("meld") in ("top", "bundel") and not v.get("gemeld") and v.get("status") == "klaar"]
            for v in items:
                v["gemeld"] = _iso()
            self._save(store)
        if not items:
            return
        items.sort(key=self._score, reverse=True)
        voor = f" voor {self.cfg['naam']}" if self.cfg.get("naam") else ""
        self._stuur_bundel(items, f"💼 {len(items)} nieuwe vacature{'s' if len(items) != 1 else ''}{voor}")

    def _stuur_los(self, v):
        sub = " · ".join(x for x in (v.get("org"), v.get("plaats", "").split(",")[0],
                                    f"{v['reistijd']} min" if v.get("reistijd") else "", v.get("sal_txt")) if x)
        uitleg = v.get("ai_uitleg") or ""
        url = v.get("url") or self.dashboard
        for svc in self._notify_all():
            self.call_service(svc, title=f"⭐ {self._score(v)} · {v['titel']}"[:120],
                              message=(sub + ("\n" + uitleg if uitleg else ""))[:400], data={
                                  "tag": f"vac_{v['id']}", "group": "vacatures", "channel": "Vacatures",
                                  "clickAction": url, "url": url,
                                  "actions": [
                                      {"action": "URI", "title": "Openen", "uri": url},
                                      {"action": f"VAC_UP_{v['id']}", "title": "👍"},
                                      {"action": f"VAC_DOWN_{v['id']}", "title": "👎"},
                                  ]})

    def _stuur_bundel(self, items, titel):
        regels = [f"{self._score(v)} · {v['titel'][:55]} — {v.get('org', '')[:30]}" for v in items[:8]]
        if len(items) > 8:
            regels.append(f"… en nog {len(items) - 8}")
        for svc in self._notify_all():
            self.call_service(svc, title=titel, message="\n".join(regels), data={
                "tag": f"vac_bundel_{int(time.time())}", "group": "vacatures", "channel": "Vacatures",
                "clickAction": self.dashboard, "url": self.dashboard})

    def _melding_iedereen(self, titel, tekst, tag="vac_info"):
        for svc in self._notify_all():
            self.call_service(svc, title=titel, message=tekst, data={
                "tag": tag, "group": "vacatures", "channel": "Vacatures", "clickAction": self.dashboard})

    def _notify_all(self):
        uit = []
        for p in self.personen.values():
            n = (p or {}).get("notify") if isinstance(p, dict) else None
            if n:
                uit.append(n.replace("notify.", "notify/"))
        return uit

    def _is_nacht(self):
        nu = _now().strftime("%H:%M")
        s, e = self.nacht_start, self.nacht_eind
        return (s <= nu or nu < e) if s > e else (s <= nu < e)

    # ------------------------------------------------------------------ feedback en acties

    def on_notif_action(self, event_name, data, **kwargs):
        m = re.fullmatch(r"VAC_(UP|DOWN)_([0-9a-f]{12})", str(data.get("action", "")))
        if not m:
            return
        self.feedback(m.group(2), "up" if m.group(1) == "UP" else "down")
        if m.group(1) == "DOWN":
            for svc in self._notify_all():
                self.call_service(svc, message="clear_notification", data={"tag": f"vac_{m.group(2)}"})

    def on_actie(self, event_name, data, **kwargs):
        actie = str(data.get("actie") or "")
        try:
            payload = data.get("data") or {}
            if isinstance(payload, str):
                payload = json.loads(payload) if payload.strip() else {}
        except ValueError:
            payload = {}
        self.log(f"actie '{actie}' {payload}")
        try:
            if actie == "feedback":
                self.feedback(str(payload.get("id")), str(payload.get("oordeel") or "none"))
            elif actie == "nu":
                self.ronde()
            elif actie == "cv":
                self.maak_profiel(geforceerd=bool(payload.get("overschrijf")))
            elif actie == "herbeoordeel":
                self.herbeoordeel()
            elif actie == "test":
                self._melding_iedereen("💼 Vacaturemonitor werkt",
                                       "Zo ziet een melding eruit. Tik om het dashboard te openen.", tag="vac_test")
                self._status("Testmelding verstuurd")
        except Exception as err:  # noqa: BLE001
            self.log(f"actie '{actie}' mislukt: {err!r}", level="ERROR")
            self._status(f"⚠️ {actie} mislukt: {err}")

    def herbeoordeel(self):
        if not self._ai_actief():
            self._herbereken()
            self._status("Regelscores opnieuw berekend")
            return
        with self.lock:
            store = self._load()
            n = 0
            for v in store["vac"].values():
                if v.get("status") == "klaar":
                    v["status"] = "te_beoordelen"
                    n += 1
            self._save(store)
        self._status(f"{n} vacatures opnieuw naar de AI")
        threading.Thread(target=self.start_batch, daemon=True).start()

    def feedback(self, vid, oordeel):
        with self.lock:
            store = self._load()
            v = store["vac"].get(vid)
            if not v:
                return
            oud = store["feedback"].get(vid)
            if oud == oordeel:
                return
            woorden = set(_norm(v["titel"]).split()) - {"en", "de", "het", "van", "voor", "in", "and", "of", "the"}
            delta = {"up": 3, "down": -3}
            for w in woorden:
                g = store["gewichten"].get(w, 0) - delta.get(oud, 0) + delta.get(oordeel, 0)
                g = max(-15, min(15, g))
                if g:
                    store["gewichten"][w] = g
                else:
                    store["gewichten"].pop(w, None)
            if oordeel in ("up", "down"):
                store["feedback"][vid] = oordeel
                v["feedback"] = oordeel
            else:
                store["feedback"].pop(vid, None)
                v.pop("feedback", None)
            self._save(store)
            self.publish(store)
        self.log(f"feedback {oordeel} op '{v['titel']}'")

    # ------------------------------------------------------------------ publiceren

    def ensure_published(self, **kwargs):
        if self.get_state(self.sensor) in (None, "unavailable", "unknown"):
            self.publish()

    def publish(self, store=None, status=None):
        store = store or self._load()
        if status:
            store["status"] = {"tekst": status, "op": _iso()}
        velden = ("id", "titel", "org", "plaats", "url", "bronnen", "datum", "gevonden_op", "sal_txt", "uren",
                  "reistijd", "km", "regel_score", "ai_score", "ai_uitleg", "spoor", "niveau", "feedback", "remote")
        zicht, uit = [], []
        for v in store["vac"].values():
            if v.get("status") == "uit":
                uit.append(v)
            elif v.get("status") in ("klaar", "te_beoordelen", "bij_ai"):
                zicht.append(v)
        zicht = [v for v in zicht if self._score(v) >= 15 or v.get("feedback")]
        zicht.sort(key=lambda v: (self._score(v), v.get("gevonden_op", "")), reverse=True)
        grens_nieuw = (_now() - timedelta(days=NIEUW_DAGEN)).isoformat()
        recent = [v for v in zicht if v.get("gevonden_op", "") >= grens_nieuw][:MAX_RECENT]
        ouder = [v for v in zicht if v.get("gevonden_op", "") < grens_nieuw]
        zicht = recent + ouder[:max(0, MAX_DASHBOARD - len(recent))]
        zicht.sort(key=lambda v: (self._score(v), v.get("gevonden_op", "")), reverse=True)
        uit.sort(key=lambda v: v.get("gevonden_op", ""), reverse=True)
        lr = store.get("laatste_ronde") or {}
        pinfo = store.get("profiel_info") or {}
        self.set_state(self.sensor, state=str(len(zicht)), replace=True, attributes={
            "friendly_name": "Vacatures",
            "icon": "mdi:briefcase-search-outline",
            "versie": VERSIE,
            "naam": self.cfg.get("naam") or "",
            "sporen": [{"id": s["id"], "label": s.get("label") or s["id"]} for s in self.cfg["sporen"]],
            "vacatures": [{k: v.get(k) for k in velden} | {"status": v.get("status"), "score": self._score(v)}
                          for v in zicht],
            "weggefilterd": [{"id": v["id"], "titel": v["titel"], "org": v.get("org"), "url": v.get("url"),
                              "reden": v.get("reden"), "gevonden_op": v.get("gevonden_op")} for v in uit[:60]],
            "status": (store.get("status") or {}).get("tekst", ""),
            "status_op": (store.get("status") or {}).get("op", ""),
            "laatste_ronde": {k: lr.get(k) for k in ("start", "eind", "indeed", "linkedin", "nieuw")},
            "fouten": (lr.get("fouten") or [])[:10],
            "profiel": {
                "aanwezig": self._heeft_profiel(),
                "zoektermen": len(self.cfg["zoektermen"]),
                "cv": pinfo.get("cv"),
                "op": pinfo.get("op"),
                "melding": pinfo.get("melding"),
                "map": self.map,
                "sleutel": bool(self._api_key()),
                "bezig": self.cv_bezig,
            },
            "ai": {
                "aan": self._ai_actief(),
                "model": self._actief_model(store) if self._ai_actief() else None,
                "kosten_maand": round(self._kosten_maand(store), 2),
                "budget": self.budget,
                "batch": bool(store.get("batch")),
                "fout": (store.get("ai_fout") or {}).get("tekst"),
            },
            "drempel": self.cfg["drempel_dashboard"],
            "max_reistijd": self.cfg["max_reistijd_min"],
            "bezig": self.bezig,
        })
        if status:
            self._save(store)

    def _status(self, tekst):
        with self.lock:
            self.publish(self._load(), status=tekst)

    # ------------------------------------------------------------------ opslag

    def _opruimen(self, store):
        grens = (_now() - timedelta(days=BEWAAR_DAGEN)).isoformat()
        for vid in [k for k, v in store["vac"].items() if v.get("gevonden_op", "") < grens and not v.get("feedback")]:
            store["vac"].pop(vid, None)
        grens_uit = (_now() - timedelta(days=14)).isoformat()
        for vid in [k for k, v in store["vac"].items() if v.get("status") == "uit" and v.get("gevonden_op", "") < grens_uit]:
            store["vac"].pop(vid, None)

    @staticmethod
    def _prune(gezien):
        if len(gezien) > MAX_GEZIEN:
            for k in sorted(gezien, key=gezien.get)[: len(gezien) - MAX_GEZIEN]:
                gezien.pop(k, None)
        return gezien

    @staticmethod
    def _get(url, headers=None, timeout=25):
        req = urllib.request.Request(url, headers=headers or {"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    def _load(self):
        try:
            with open(self.data_file, encoding="utf-8") as fh:
                store = json.load(fh)
        except (OSError, ValueError):
            store = {}
        for k in ("vac", "gezien", "feedback", "gewichten", "reis", "kosten"):
            store.setdefault(k, {})
        store.setdefault("batch", None)
        return store

    def _save(self, store):
        tmp = self.data_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh, ensure_ascii=False)
        os.replace(tmp, self.data_file)
