# MiCAR Register Tracker

Doorzoekbare spiegel van de 5 officiële MiCAR-registers (whitepapers, ART-uitgevers,
EMT-uitgevers, CASPs, non-compliant entiteiten), automatisch bijgewerkt via GitHub Actions.
Het CASPs-register bevat daarnaast ook CASPs die (nog) alleen bij de AFM vergund/genotificeerd
zijn — zie "AFM in het CASPs-register" hieronder.

Zie `ESMA_MiCAR_Register_Tracker_Ontwerp.md` voor het volledige ontwerp (datamodel, site-architectuur, UI).
Deze repo bevat zowel de **scraper** als de **site** (statisch, voor GitHub Pages).

## Wat de scraper doet

`scraper/fetch_esma.py`:

1. Downloadt de 5 officiële CSV's rechtstreeks van esma.europa.eu, én het AFM-cryptoregister
   (een los `.xlsx`-bestand van afm.nl — zie "AFM in het CASPs-register" hieronder)
   rechtstreeks van afm.nl.
2. Normaliseert elk bestand naar JSON (`data/*.json`), waarbij herhaalde rijen per
   entiteit (CASPs-diensten, whitepapers per uitgever) worden gegroepeerd tot één record
   met een array-veld. Voor CASPs worden ESMA's eigen export en AFM's register hierbij ook
   direct samengevoegd (zie hieronder).
3. Vergelijkt de nieuwe stand met de vorige commit van `/data` en bepaalt wat is
   toegevoegd, gewijzigd of verdwenen — inclusief een veldniveau-omschrijving voor CASPs
   (bv. "Bewaring toegevoegd aan dienstverlening", "nu ook aangeboden in: BE, DE") die ook in
   de Slack-melding terechtkomt (zie "Slack-meldingen" hieronder).
4. Schrijft `data/meta.json` (laatst gecontroleerd, aantallen per register) en
   `data/history/changelog.json` (append-only wijzigingslog).

### AFM in het CASPs-register

Er is bewust géén apart AFM-register (meer) op de site — AFM's
[cryptoregister](https://www.afm.nl/en/sector/registers/vergunningenregisters/cryptopartijen)
bevat toch alleen CASPs, dus die worden direct in `data/casps.json` opgenomen in plaats van in
een eigen tabblad. AFM publiceert een Nederlandse CASP's vergunning/notificatie/dienst vaak
eerder dan ESMA's EU-brede, ietwat trager gepubliceerde verzamelregister — voor een in
Nederland gevestigde en vergunde CASP is de AFM-bron dus geregeld actueler.

`merge_esma_and_afm_casps()` in `fetch_esma.py` regelt dit samenvoegen:

- Een AFM-entiteit wordt gematcht aan een ESMA-entiteit op LEI (of, als een van beide geen LEI
  heeft, op genormaliseerde naam).
- Staat een AFM-entiteit al in ESMA's eigen export? Dan wordt er niets toegevoegd — geen
  dubbele rij, geen dubbele "toegevoegd"-melding.
- Staat een AFM-entiteit nog niet in ESMA's export? Dan komt hij erbij, gemarkeerd
  `source: "afm"` (zichtbaar in het detailpaneel als "Databron: AFM"), mét de AFM-specifieke
  velden (vergunningsnummer, type vergunning, EU-paspoort, gelijkwaardige dienstverlening) die
  ESMA's CASPS-export niet heeft.
- Zodra diezelfde entiteit later ook in ESMA's eigen export verschijnt, neemt de ESMA-versie
  het over (`source: "esma"`) — het record behoudt daarbij zijn bestaande id, zodat dit nooit
  als een "verwijderd" + "toegevoegd"-paar in de changelog/Slack-melding verschijnt.
- De LEI zelf wordt ook tussen beide bronnen gereconcilieerd (`_reconcile_lei()`): is er precies
  één kant met een geldige LEI (20 tekens, `clean_lei()`), dan wint die, ongeacht welke bron
  verder de overhand heeft. Zijn beide ongeldig, of geldig-maar-verschillend (zeldzaam), dan
  wordt GLEIF's publieke, gratis LEI-database (`api.gleif.org`) geraadpleegd als scheidsrechter
  — alleen bij een ondubbelzinnige, actieve match op naam. GLEIF-aanroepen falen altijd stil
  (nooit de scrape blokkerend); levert dat niets bruikbaars op, dan blijft de LEI "onbekend"
  in plaats van dat er geraden wordt.

De AFM publiceert dit register als een los `.xlsx`-bestand (geen CSV-API zoals ESMA), dus
`fetch_afm_rows()`/`normalize_afm()` in `fetch_esma.py` gebruiken `openpyxl` om het in te
lezen. Sinds december 2026 zet AFM de publicatiedatum in de bestandsnaam
(`register-cryptopartijen-20261222.xlsx`); de oude vaste naam verwijst naar een "Pagina niet
gevonden"-pagina. `find_afm_xlsx_url()` leest daarom de actuele downloadlink van AFM's
registerpagina en valt alleen terug op de oude vaste naam als die pagina geen link bevat. AFM
herformatteert dit bestand af en toe (kolomvolgorde, titelregels) — de parser zoekt
daarom dynamisch naar de rij die begint met "Entity name" in plaats van een vaste rij-offset
aan te nemen. Is AFM's bestand tijdelijk niet bereikbaar (of leeg)? Dan gebruikt de scraper
ESMA's data plus de AFM-only CASPs uit de vorige snapshot (`_carry_over_afm_records()`), zodat
die niet onterecht als "verwijderd" en de dag erna als "nieuw" worden gemeld. Dat telt niet mee
als "alle bronnen mislukt" en faalt de run dus niet.

### Beveiliging tegen kapotte downloads

Een download die niet op het echte register lijkt, wordt geweigerd. De vorige snapshot blijft dan
staan, er komen geen wijzigingen in de changelog en er gaat geen wijzigingsmelding naar Slack:

- **Ontbrekende kolommen** (`validate_register_rows()`): bijvoorbeeld een HTML-foutpagina van
  ESMA's WAF of van ScrapingAnt die toch met HTTP 200 terugkomt.
- **Sterke daling van het aantal records** (`validate_record_count()`): krimpt een register met
  meer dan de helft in één run (vanaf 20 records), dan wordt dat als kapotte download gezien.
  Is zo'n daling echt? Draai de workflow dan handmatig met de optie **allow_large_drop** aan.

Een geweigerde of mislukte bron komt in `data/meta.json` terecht (`last_errors` en
`register_status` met de laatste geslaagde update per register). De site toont dan bij dat
register (en op het dashboard) een waarschuwing dat de gegevens mogelijk verouderd zijn.

## Automatisering

`.github/workflows/scrape.yml` draait de scraper eenmaal per dag om 08:00 Nederlandse tijd, en
via handmatige trigger (`workflow_dispatch`, te vinden onder de "Actions"-tab van de repo). Bij
een wijziging committeert en pusht de workflow `/data` automatisch — zonder wijziging gebeurt er
niets (behalve dat `meta.json`'s `last_checked` bijwerkt, ook gecommit). Lukt de push na drie
pogingen niet, dan faalt de workflow (rood in de Actions-tab), zodat dat niet onopgemerkt blijft.

Let op: GitHub start geplande workflows niet altijd op tijd. Bij drukte kan een run uren later
starten of een dag helemaal overslaan; dat ligt aan GitHub, niet aan de scraper.

GitHub Actions cron kent alleen UTC, geen tijdzones/zomertijd — daarom staan er in `scrape.yml`
twee cron-regels (`0 7 * 11,12,1,2,3 *` voor de wintermaanden = 08:00 CET, en
`0 6 * 4,5,6,7,8,9,10 *` voor de zomermaanden = 08:00 CEST) in plaats van één. Rond de exacte
overgangsdatum (laatste zondag van maart/oktober) loopt dit een paar dagen 1 uur uit de pas —
een geaccepteerde beperking, want cron kan geen "lokale kloktijd" uitdrukken.

**Let op:** ESMA ververst het interim-register zelf maar wekelijks (het AFM-register wisselt
vaker). Dagelijks checken pikt een update dus ruim op tijd op zonder te wachten op de
eerstvolgende geplande check.

## ESMA-proxy (SCRAPINGANT_API_KEY)

Sinds 22-10-2026 blokkeert ESMA's CloudFront/WAF elk verzoek vanaf een GitHub Actions-runner
(bevestigd: zelfs een kale `curl` met browser-headers krijgt 403 — dit is dus een blokkade op
het IP-adres van de runner zelf, niet op te lossen door headers/User-Agent aan te passen).
`fetch_csv_text()` in `fetch_esma.py` routeert de 5 ESMA-downloads daarom via
[ScrapingAnt](https://scrapingant.com)'s residential-proxypool (`browser=false` +
`proxy_type=residential`, zodat de respons ongewijzigd blijft en geen onnodige
browser-rendering-kosten maakt) wanneer het secret `SCRAPINGANT_API_KEY` is gezet.

Eenmalige setup:

1. Maak een gratis account op [scrapingant.com](https://scrapingant.com) (inloggen via GitHub of
   Google kan, geen creditcard nodig) — 10.000 gratis credits per maand, ruim voldoende voor deze
   5 bestanden × 1 keer per dag (~3.750 credits/maand bij 25 credits per request).
2. Kopieer de API-key van het dashboard.
3. Zet 'm als GitHub-repository-secret: **Settings → Secrets and variables → Actions → New
   repository secret**, naam `SCRAPINGANT_API_KEY`.

Zonder dit secret valt `fetch_csv_text()` terug op een rechtstreeks verzoek aan ESMA — wat werkt
zodra/als ESMA de blokkade ooit weer opheft, maar tot die tijd faalt de "Run scraper"-stap dan
weer met dezelfde 403 op alle 5 registers (zie `run()`'s "elk register mislukt"-gedrag hieronder).

Niet elk proxy-adres krijgt van ESMA hetzelfde antwoord: sinds 16-12-2026 gaf `ARTZZ.csv` via
ScrapingAnt elke dag een 404, terwijl hetzelfde bestand in een browser gewoon te downloaden was.
`fetch_csv_text()` probeert een download daarom tot 3 keer via ScrapingAnt (telkens via een
ander proxy-adres) en daarna nog één keer rechtstreeks bij ESMA. Mislukt alles, dan wordt de
eerste ScrapingAnt-fout gemeld.

## Slack-meldingen

De workflow post een Slack-bericht zodra een run een échte wijziging vindt (nieuw/gewijzigd/
verwijderd record in één van de 5 registers) — niet bij elke run, want elke run herschrijft
`generated_at`/`last_checked` sowieso (zie `steps.scrape.outputs.real_changes` in
`scrape.yml`).

Het bericht toont per register een telling in plaats van een regel per gewijzigde partij: een
🆕/✏️/❌-icoon, het aantal, en het register (bv. "🆕 3 nieuwe CASPs" / "✏️ 1 gewijzigde
EMT-uitgever"). De registers verschijnen altijd in dezelfde volgorde — CASPs, EMT, ART,
Whitepapers, Non-compliant — en alleen wat van toepassing is wordt genoemd: een register zonder
activiteit die run krijgt geen regel, en binnen een register komt eerst het aantal nieuwe, dan
gewijzigde, dan verwijderde entiteiten (ook alleen als dat aantal > 0 is). Welke specifieke
partij het precies betreft, en wat er bij een wijziging precies veranderde, staat niet meer in
het bericht zelf — dat is één klik verderop via de "Changelog"-knop op het bericht (zie stap 4
hieronder) of de changelog-pagina van de site zelf.

Eenmalige setup:

1. Maak in Slack (via **Workflow Builder** → "New Workflow" → trigger "From a webhook") een
   workflow met één tekstvariabele, genaamd `message`, die die variabele in een "Send a
   message"-stap post naar het gewenste kanaal.
2. Kopieer de webhook-URL die Workflow Builder je geeft (`https://hooks.slack.com/triggers/...`).
3. Zet die URL als GitHub-repository-secret: **Settings → Secrets and variables → Actions →
   New repository secret**, naam `SLACK_WEBHOOK_URL`.
4. Voeg de link naar de changelog toe als een **knop** op diezelfde "Send a message"-stap
   (**Add a button** → Button label "Changelog", Behaviour "Open link", URL
   `https://woltersom.github.io/micar-registers/changelog.html`) — niet via de `message`-variabele.
   Slack past mrkdwn (bold/italic/`<url|label>`-links) namelijk alleen toe op tekst die je zelf
   rechtstreeks in Workflow Builder typt of instelt, nooit op de inhoud van een ingevoegde
   variabele (die wordt altijd letterlijk, ongeïnterpreteerd geplakt — vandaar dat die opmaak
   eerder als kale tekens verscheen). Een knop is de native, betrouwbare manier om dit op te
   lossen zonder de volledige URL te tonen. Omdat die URL nooit wijzigt, hoeft dit maar één keer.

Daarnaast stuurt de workflow via dezelfde webhook een aparte melding ("🔧 MiCAR-scraper: status
van de bronnen gewijzigd") wanneer een bron begint te falen (⚠️) of weer werkt (✅). Een bron die
dagen achter elkaar faalt, levert dus één melding op, niet elke dag een.

Zonder het `SLACK_WEBHOOK_URL`-secret slaat de workflow de Slack-stap stilzwijgend over
(`continue-on-error`) — de rest van de scrape/site-update blijft gewoon werken.

## De site

Volledig statisch (geen build-stap, geen backend) — vanilla HTML/CSS/JS die `data/*.json`
rechtstreeks met `fetch()` uitleest:

- `index.html` — dashboard met aantallen per register en de meest recente wijzigingen.
- `register.html?type=casps|art|emt|whitepapers|non_compliant` — doorzoekbare/filterbare/
  sorteerbare tabel per register, met een detailpaneel per record en CSV-export van de huidige
  selectie. Voor CASPs toont het detailpaneel bij AFM-gemergde records ("Databron: AFM")
  ook de AFM-specifieke velden.
- `changelog.html` — volledige wijzigingsgeschiedenis, filterbaar op register en type
  (nieuw/gewijzigd/verwijderd).
- `assets/js/app.js` — alle rendering/filter/sort/zoek-logica; `assets/css/style.css` —
  styling.

Werkt direct via GitHub Pages zodra Pages op de repo-root (branch `main`) is ingesteld
(**Settings → Pages → Source: Deploy from a branch → `main` / `/ (root)`**).

## Lokaal draaien

```bash
cd scraper
pip install -r requirements.txt
python fetch_esma.py
```

Dit vult (of werkt bij) de `data/`-map in de repo-root.

Tests draaien (vereist Python 3.10+ en Node 18+):

```bash
pip install -r scraper/requirements.txt
npm install
npm test
```

`npm test` draait eerst `test_fixtures/run_tests.py` (scraper, zonder netwerk) en daarna de
jsdom-tests voor de site. Dezelfde tests draaien automatisch in GitHub Actions
(`.github/workflows/tests.yml`) bij elke codewijziging.

## Setup checklist

1. Maak de GitHub-repo aan (publiek of privé — GitHub Pages werkt met beide op een
   account/organisatie met Pages-toegang) en push deze inhoud.
2. Onder **Settings → Actions → General → Workflow permissions**: zet op
   "Read and write permissions" (nodig zodat de workflow naar `data/` kan pushen).
3. Draai de workflow eenmalig handmatig (Actions-tab → "ESMA MiCAR register scrape" →
   "Run workflow") om de eerste snapshot te vullen.
4. Onder **Settings → Pages**: source op "Deploy from a branch", branch `main`, map `/ (root)`.
   De site (`index.html` e.v.) verschijnt dan op de Pages-URL van de repo.

## Verificatie

De parsing/groepering/diff-logica is getest tegen echte fragmenten van alle 5 ESMA-CSV's
(zie `test_fixtures/`, incl. `run_tests.py`) — o.a. correcte groepering van meerdere
diensten per CASP, meerdere whitepapers per EMT-/ART-uitgever, deduplicatie van een
letterlijk dubbele rij in het non-compliant register, en correcte detectie van
toegevoegde/gewijzigde/verwijderde records tussen twee runs. `normalize_afm()` is apart
getest tegen echte rijen uit het live AFM-register (vergunning, notificatie, cross-border/
incoming passport, ingetrokken vergunning, gemengde hoofdletters in landcodes) om te
verifiëren dat de datums, diensten-codes en EU-paspoortlanden correct worden geparsed.
`merge_esma_and_afm_casps()` is apart getest op: een AFM-only entiteit die eenmalig wordt
toegevoegd (`source: "afm"`), een AFM-entiteit die al in ESMA's export staat (geen dubbele
rij), een AFM-entiteit die later "overstapt" naar ESMA's eigen export met behoud van hetzelfde
id (nooit een verwijderd+toegevoegd-paar, en de interne source-wisseling zelf genereert nooit
een melding), matching op genormaliseerde naam wanneer een LEI ontbreekt, en correcte
gewijzigd-detail bij een dienst-wijziging op een AFM-only record. Alle checks slagen.

De front-end (`assets/js/app.js`) is los daarvan getest met een jsdom-harnas tegen dezelfde
echte ESMA-fragmenten plus een AFM-gemergde CASP-fixture: per register is gecontroleerd dat de
tabel rendert, zoeken de resultaten terecht versmalt, kolomsortering (op/neer) niet crasht, en
het detailpaneel correct opent — voor alle 5 registers, inclusief het lege ART-register. Voor
CASPs is bovendien gecontroleerd dat AFM's "(x) omschrijving"-format voor diensten correct
wordt herkend door dezelfde dienst-iconen als bij ESMA-native CASPs, dat het detailpaneel
"Databron: AFM" plus de AFM-specifieke velden alleen toont bij een AFM-gemergd record (en niet
bij een ESMA-native record), en dat het vergunningstype (vergunning/notificatie/cross-border)
in dat detailpaneel correct wordt vertaald. Alle checks slagen.

`run_tests.py` test ook de beveiliging tegen kapotte downloads: een HTML-foutpagina in plaats
van de CSV, een sterke daling van het aantal records (en `ALLOW_LARGE_DROP`), een onbereikbaar of
leeg AFM-register, en dat een foutmelding naar Slack maar één keer per storing gaat.

## Data-attributie

Bronnen: [ESMA Interim MiCA Register](https://www.esma.europa.eu/esmas-activities/digital-finance-and-innovation/markets-crypto-assets-regulation-mica)
en het [AFM-cryptoregister](https://www.afm.nl/en/sector/registers/vergunningenregisters/cryptopartijen).
De whitepapers in dit register zijn niet beoordeeld of goedgekeurd door een toezichthouder;
afwezigheid uit het non-compliant register is geen bewijs van vergunning.
