# Fritz!Analyze

Selbst gehostetes DSL-Monitoring für die **FRITZ!Box 7530** (und andere DSL-FRITZ!Boxen) mit
Ausfallprotokoll für den Nachweis gegenüber dem Provider.

- Fragt zyklisch alle relevanten DSL-Werte per **TR-064** und ergänzend über die Weboberfläche
  (**data.lua**) ab: Sync-/Max-Raten, SNR-Marge, Dämpfung, Sendeleistung, CRC/FEC/HEC-Fehler,
  ES/SES, Resyncs, Init-Fehler, DSL-/PPP-Verbindungsdauer, Profil, Vectoring, DSLAM-Hersteller,
  Verbindungsstatus u. v. m.
- Speichert die Zeitreihe in **SQLite** und zeigt sie in einem Browser-Dashboard (Diagramme,
  aktueller Status, Zeiträume 1 h – 30 Tage oder frei wählbar).
- **Webhook** für die UniFi UDM (`POST /api/webhook/outage`): Bei WAN-Ausfall wird sofort ein
  vollständiger DSL-Snapshot inkl. Rohdaten gespeichert und ein Ereignis mit Verlauf davor/danach angelegt.
- **Automatische Ausfallerkennung** aus dem Polling: DSL-Sync verloren, Resync zwischen zwei Abfragen,
  PPP-Trennung, PPP-Neueinwahl bei stabiler Leitung, FRITZ!Box nicht erreichbar/Neustart.
- **Export** als JSON und CSV sowie **druckbarer Bericht** (HTML → „Als PDF speichern“) pro Ereignis
  oder für einen Zeitraum – geeignet als Nachweis für die Störungsmeldung.
- **Mock-FRITZ!Box** zum Testen ohne echte Hardware.

![Dashboard](docs/dashboard.png)

---

## Deployment mit Portainer (empfohlen)

1. **Stacks → Add stack**, Name z. B. `fritz-analyze`, Build method **Repository**.
2. Repository URL: `https://github.com/tlowcode/FritzAnalyzer`, Reference: `refs/heads/main`,
   Compose path: `docker-compose.yml`.
   Da das Repository privat ist: **Authentication** aktivieren, GitHub-Benutzername und ein
   Personal Access Token (fine-grained, nur dieses Repo, Recht *Contents: Read-only*) eintragen.
3. Unter **Environment variables** mindestens setzen (alternativ „Load variables from .env file“ mit
   einer nach `.env.example` ausgefüllten Datei):

   | Name | Beispiel |
   |---|---|
   | `FRITZ_HOST` | `192.168.178.1` |
   | `FRITZ_USER` | `fritzanalyze` |
   | `FRITZ_PASSWORD` | `…` |
   | `WEBHOOK_TOKEN` | Ergebnis von `openssl rand -hex 24` |
   | `HTTP_PORT` | `8000` (optional, Port auf dem Docker-Host) |
   | `LINE_LABEL` | optional, z. B. Anschluss/Vertragsnummer |

   Alle weiteren Variablen siehe [Konfiguration](#konfiguration-umgebungsvariablen); ohne Angabe gelten die Standardwerte.
4. **Deploy the stack.** Portainer klont das Repository und baut das Image direkt auf dem Docker-Host
   (kein Container-Registry nötig). Optional **GitOps updates** aktivieren, damit neue Commits automatisch
   übernommen werden; manuell über *Pull and redeploy* (mit „Re-pull image“/Neu-Build).

Dashboard: **http://<docker-host>:8000**. Die SQLite-Datenbank liegt im benannten Volume
`fritz-analyze_fritz-analyze-data` und bleibt bei Updates erhalten.

## Deployment mit Docker Compose (Kommandozeile)

```bash
git clone https://github.com/tlowcode/FritzAnalyzer.git fritz-analyze && cd fritz-analyze
cp .env.example .env          # FRITZ_HOST, FRITZ_USER, FRITZ_PASSWORD, WEBHOOK_TOKEN eintragen
docker compose up -d --build
```

Dashboard: **http://<docker-host>:8000**. Daten im Volume `fritz-analyze_fritz-analyze-data`.

### Ausprobieren ohne FRITZ!Box (Mock-Modus)

```bash
docker compose -f docker-compose.mock.yml up -d --build
```

In Portainer genauso als eigener Stack mit Compose path `docker-compose.mock.yml` (keine Variablen nötig).

Dashboard: **http://localhost:8001** – die Mock-Box simuliert eine VDSL2-17a-Leitung mit Vectoring,
abendlichem Störpegel, CRC-/FEC-Fehlern und gelegentlichen Resyncs; 48 Stunden Verlauf werden beim
ersten Start erzeugt. Webhook-Token im Mock: `test123`.

```bash
# Webhook wie von der UDM
curl -X POST "http://localhost:8001/api/webhook/outage?token=test123" \
     -H "Content-Type: application/json" -d '{"alarm":{"name":"WAN offline"}}'
```

Ohne Docker (Python ≥ 3.11):

```bash
pip install -r requirements.txt
FRITZ_MOCK=true DB_PATH=./data/mock.db WEBHOOK_TOKEN=test123 uvicorn app.main:app --port 8000
```

---

## FRITZ!Box vorbereiten

1. **TR-064 aktivieren:** *Heimnetz → Netzwerk → Netzwerkeinstellungen → Heimnetzfreigaben →*
   **„Zugriff für Anwendungen zulassen“** einschalten. (Bei älteren FRITZ!OS-Versionen unter
   *Heimnetz → Heimnetzübersicht → Netzwerkeinstellungen*.)
2. **Eigenen Benutzer anlegen:** *System → FRITZ!Box-Benutzer → Benutzer hinzufügen*
   - Name z. B. `fritzanalyze`, sicheres Passwort
   - **Zugang aus dem Internet erlaubt:** aus
   - Rechte: **„FRITZ!Box Einstellungen“** aktivieren – nötig für die DSL-Informationen über TR-064
     und die DSL-Statistikseiten (data.lua). Alle anderen Rechte (Sprachnachrichten, Smart Home,
     NAS, VPN …) können aus bleiben.
3. Die Werte in `.env` eintragen:

   ```env
   FRITZ_HOST=192.168.178.1
   FRITZ_USER=fritzanalyze
   FRITZ_PASSWORD=…
   ```

Fritz!Analyze liest ausschließlich – es werden keine Einstellungen verändert. Die Zwei-Faktor-
Bestätigung des FRITZ!OS betrifft nur Konfigurationsänderungen und stört daher nicht.

**Hinweis zu data.lua:** Viele FRITZ!OS-Versionen liefern die Fehlerzähler über TR-064 nur
unvollständig oder als 0. Deshalb liest Fritz!Analyze zusätzlich die Seiten *DSL-Informationen →
Übersicht/Statistik* der Weboberfläche (Login per PBKDF2/MD5-Challenge, wie im Browser). Das Format
dieser internen Schnittstelle ändert AVM gelegentlich – die Werte werden heuristisch ausgelesen, die
Rohdaten werden bei jedem Ereignis vollständig mitgespeichert. Schlägt data.lua fehl, läuft das
Monitoring mit TR-064 weiter (neuer Versuch alle 10 Minuten). Abschalten: `FRITZ_USE_DATALUA=false`.

---

## UniFi-Webhook einrichten (UDM / UDM-Pro / UDR / UCG)

Fällt das Internet aus, ruft die UDM über das **lokale Netz** Fritz!Analyze auf. Daraufhin wird sofort
die FRITZ!Box abgefragt (die ist im LAN weiterhin erreichbar), ein vollständiger Snapshot gespeichert
und ein Ereignis „WAN-Ausfall (UniFi-Webhook)“ angelegt.

1. Token erzeugen und in `.env` als `WEBHOOK_TOKEN` eintragen, Container neu starten:

   ```bash
   openssl rand -hex 24
   docker compose up -d
   ```

   In Portainer: Stack → *Editor*/*Environment variables* → `WEBHOOK_TOKEN` setzen → *Update the stack*.

2. In der **UniFi Network**-App: **Alarm Manager** öffnen (je nach Version unter *Einstellungen →
   Benachrichtigungen / Alarm Manager* oder über das Glocken-Symbol) → **Alarm erstellen**:
   - **Auslöser (Trigger):** WAN-/Internet-Ereignis, z. B. *„WAN Offline“*, *„Internet Connection Lost“*
     bzw. *„ISP Connection Lost“* (Bezeichnung je nach Version). Bei Dual-WAN den DSL-WAN-Port wählen.
   - **Aktion:** **Webhook**
     - Methode: `POST`
     - URL (LAN-Adresse des Docker-Hosts!):

       ```
       http://192.168.1.10:8000/api/webhook/outage?token=<WEBHOOK_TOKEN>
       ```

     - Falls die UniFi-Version eigene Header erlaubt, kann das Token alternativ als Header
       `X-Webhook-Token: <WEBHOOK_TOKEN>` oder `Authorization: Bearer <WEBHOOK_TOKEN>` gesendet werden.
3. Optional einen zweiten Alarm für die Wiederherstellung (*„WAN Online“* / *„Internet Connection
   Restored“*) mit der URL

   ```
   http://192.168.1.10:8000/api/webhook/recovery?token=<WEBHOOK_TOKEN>
   ```

   anlegen – damit wird das Ereignis geschlossen und die Ausfalldauer erfasst.
4. Testen – im Alarm Manager per „Test“/„Senden“, oder von einem Rechner im LAN:

   ```bash
   curl -X POST "http://192.168.1.10:8000/api/webhook/outage?token=<WEBHOOK_TOKEN>" \
        -H "Content-Type: application/json" -d '{"alarm":{"name":"Test"}}'
   ```

   Antwort: `{"ok":true,"event_id":…,"report":"/events/…/report",…}`

Hinweise:

- Der Webhook-Inhalt der UDM (beliebiges JSON, Formular oder Text) wird unverändert im Ereignis
  gespeichert und im Bericht angezeigt. GET-Aufrufe funktionieren ebenfalls.
- Wiederholte Webhooks innerhalb von `WEBHOOK_MERGE_SEC` (Standard 120 s) werden zu einem Ereignis
  zusammengefasst.
- Ohne gesetztes `WEBHOOK_TOKEN` ist der Webhook deaktiviert (HTTP 503).
- Die UDM muss den Docker-Host über das LAN erreichen; eine Internetverbindung ist nicht nötig.

---

## Ereignisse & Erkennung

| Typ | Quelle | Erkennung |
|---|---|---|
| WAN-Ausfall (UniFi-Webhook) | Webhook | Aufruf von `/api/webhook/outage`; Ende per `/api/webhook/recovery` |
| DSL-Synchronisation verloren | automatisch | DSL-Status ≠ `Up` (Beginn) bis wieder `Up` (Ende, inkl. neuer Sync-Raten) |
| DSL-Resynchronisation | automatisch | zwischen zwei Abfragen: LinkRetrain-/Resync-Zähler gestiegen, DSL-Verbindungsdauer zurückgesetzt oder Sync-Rate geändert |
| Internetverbindung (PPP) getrennt | automatisch | DSL synchron, aber PPP nicht `Connected` (nicht unmittelbar nach einem Resync) |
| PPP-Neueinwahl | automatisch | PPP-Uptime zurückgesetzt bei stabiler DSL-Leitung (z. B. Zwangstrennung) |
| FRITZ!Box nicht erreichbar | automatisch | TR-064-Abfrage schlägt fehl; bei gesunkener Box-Uptime als Neustart markiert |
| Manueller Snapshot | Dashboard | Button „Snapshot speichern“ |

Jedes Ereignis enthält den vollständigen Snapshot (normalisierte Werte + TR-064/data.lua-Rohdaten), den
letzten guten Messwert davor und – nach Ablauf von `OUTAGE_WINDOW_AFTER_MIN` – die Werte danach.

## Berichte & Export

| Was | URL |
|---|---|
| Ereignisbericht (druckbar, „Als PDF speichern“) | `/events/<id>/report` |
| Zeitraumbericht mit allen Ereignissen | `/report?range=7d` oder `/report?from=2026-12-01T00:00&to=2026-12-07T00:00` |
| Ereignisse JSON / CSV | `/api/events.json`, `/api/events.csv` (optional `?range=30d` oder `from`/`to`) |
| Ein Ereignis inkl. Messwerte im Fenster (JSON) | `/api/events/<id>/export.json` |
| Messwerte CSV | `/api/samples.csv?range=24h` |

Der Ereignisbericht enthält Gerätedaten (Modell, FRITZ!OS, Seriennummer), Zeitpunkt/Dauer, alle DSL-Werte
zum Ereignis im Vergleich zum letzten guten Wert, Diagramme (Sync-Rate, SNR, Dämpfung, CRC, ES/SES)
für das Fenster vor/nach dem Ereignis, weitere Ereignisse im Zeitraum, die Webhook-Daten und eine
Messwerttabelle. Diagramme sind als SVG eingebettet – der Bericht braucht kein JavaScript und druckt sauber auf A4.

## Werte kurz erklärt

| Wert | Bedeutung | Faustregel |
|---|---|---|
| Sync-Rate | aktuell ausgehandelte Datenrate | sollte stabil sein; schwankt sie bei jedem Resync stark, ist die Leitung grenzwertig |
| Max. erreichbar | theoretisch mögliche Rate (Attainable) | deutlich über der Sync-Rate = Reserve vorhanden |
| SNR-Marge | Störabstandsreserve | ≥ 6 dB ok; dauerhaft < 6 dB oder Einbrüche → Resync-Gefahr |
| Dämpfung | Leitungsdämpfung (Länge/Qualität) | ändert sich kaum; Sprünge deuten auf Leitungsprobleme |
| CRC-Fehler | nicht korrigierbare Übertragungsfehler | wenige pro Stunde unkritisch; Häufung = Störung |
| FEC-Fehler | korrigierte Fehler | hohe Werte normal, nur Trend relevant |
| ES / SES | Sekunden mit Fehlern / mit vielen Fehlern | SES sollten nahe 0 bleiben |
| Resyncs | Neusynchronisationen | jede = kurzer Totalausfall (ca. 30–90 s) |

---

## Konfiguration (Umgebungsvariablen)

| Variable | Standard | Beschreibung |
|---|---|---|
| `FRITZ_HOST` | `192.168.178.1` | IP/Hostname der FRITZ!Box |
| `FRITZ_USER` / `FRITZ_PASSWORD` | – | FRITZ!Box-Benutzer (siehe oben) |
| `FRITZ_TR064_PORT` | `49000` | TR-064-Port |
| `FRITZ_USE_DATALUA` | `true` | Zusatzwerte über die Weboberfläche lesen |
| `FRITZ_WEB_PORT` | `80` | Port der Weboberfläche |
| `FRITZ_TIMEOUT` | `10` | Timeout je Anfrage (s) |
| `MODEM_ONLY` | `auto` | `auto`: erkennt Modem-/Bridge-Betrieb (Einwahl macht z. B. die UDM) und überspringt dann PPP/IP-Abfragen und PPP-Ereignisse ohne Warnung; `true`/`false` erzwingt |
| `DSL_DOWN_CONFIRM` | `2` | DSL-Ausfall erst nach so vielen aufeinanderfolgenden „nicht synchron“-Abfragen melden |
| `POLL_INTERVAL` | `30` | Abfrageintervall (s) |
| `RETENTION_DAYS` | `400` | Messwerte älter als X Tage löschen (Ereignisse bleiben) |
| `WEBHOOK_TOKEN` | – | Token für die Webhooks (Pflicht, sonst deaktiviert) |
| `OUTAGE_WINDOW_BEFORE_MIN` / `OUTAGE_WINDOW_AFTER_MIN` | `60` / `30` | Zeitfenster für Berichte (min) |
| `WEBHOOK_MERGE_SEC` | `120` | Wiederholte Webhooks zusammenfassen (s) |
| `LINE_LABEL` | – | Text für Dashboard/Berichte, z. B. „Telekom MagentaZuhause L · Vertragsnr. …“ |
| `DB_PATH` | `/data/fritz-analyze.db` | SQLite-Datei |
| `TZ` | `Europe/Berlin` | Zeitzone für Berichte |
| `FRITZ_MOCK` | `false` | Mock-FRITZ!Box verwenden |
| `MOCK_SEED_HOURS` | `48` | Mock: Stunden an Verlaufsdaten beim ersten Start |
| `MOCK_RESYNC_PER_DAY` | `3` | Mock: mittlere Resync-Häufigkeit |
| `LOG_LEVEL` | `INFO` | Log-Level; `DEBUG` loggt jede TR-064-Rohantwort, das data.lua-JSON und die Sync-Bewertung |
| `MOCK_DSL_STATUS` / `MOCK_MODEM_ONLY` | – / `false` | Mock: `NewStatus` trotz Sync (z. B. `Initializing`) / Modembetrieb (PPP/IP: UPnPError 401) |

## API

| Methode | Pfad | Zweck |
|---|---|---|
| GET | `/api/status` | aktueller Zustand, offene Ereignisse, 24-h-Statistik |
| GET | `/api/samples?range=24h` | Zeitreihe (ab ~1500 Punkten serverseitig aggregiert) |
| GET | `/api/events?range=7d&types=dsl_down,wan_outage` | Ereignisliste |
| GET | `/api/events/<id>` | Ereignis inkl. Snapshot und Messwerten im Fenster |
| DELETE | `/api/events/<id>` | Ereignis löschen |
| POST | `/api/poll` | sofort abfragen |
| POST | `/api/events/manual` | manuellen Snapshot speichern |
| POST/GET | `/api/webhook/outage` | WAN-Ausfall melden (Token) |
| POST/GET | `/api/webhook/recovery` | WAN wieder online (Token) |
| GET | `/healthz` | Healthcheck |

## Sicherheit

Das Dashboard hat **keine eigene Anmeldung** und ist für das Heimnetz gedacht. Nicht direkt ins Internet
freigeben; für Zugriff von außen VPN (z. B. WireGuard auf der UDM) oder einen Reverse-Proxy mit
Authentifizierung verwenden. Die Webhooks sind per Token geschützt. Das FRITZ!Box-Passwort wird nur
im Container (Umgebungsvariable) gehalten.

## Tests

```bash
pip install -r requirements.txt
python tests/e2e_mock.py
python tests/test_tr064_faults.py   # oder: python -m pytest tests/
```

Der End-to-End-Test startet Fritz!Analyze mit Mock-FRITZ!Box, prüft TR-064 (Digest-Auth), data.lua-Login
(PBKDF2), Zeitreihe, Token-Schutz, Webhook inkl. Zusammenfassung und Recovery, automatische
Ausfallerkennung, Berichte und alle Exporte. Im Container: `docker compose run --rm --no-deps fritz-analyze python tests/e2e_mock.py`.

Die Mock-Box lässt sich auch einzeln starten (`python -m app.mock_fritzbox`, Port 49999, `mock`/`mock`)
und steuern: `POST /mock/resync`, `POST /mock/outage?seconds=120`, `POST /mock/deny?actions=…`
(TR-064-Aktionen mit UPnPError 606 ablehnen), `GET /mock/state`.

## Fehlersuche

- **„TR-064: Anmeldung fehlgeschlagen (401)“** – Benutzer/Passwort prüfen; Benutzer braucht das Recht
  „FRITZ!Box Einstellungen“.
- **„TR-064 DeviceInfo#GetInfo: HTTP 500 (UPnPError 606 Action Not Authorized …)“** – Anmeldung ok, aber
  dem Benutzer fehlt das Recht **„FRITZ!Box Einstellungen“** (*System → FRITZ!Box-Benutzer → Benutzer
  bearbeiten*). Jede TR-064-Aktion wird einzeln abgefragt: ein fehlschlagender Dienst wird einmalig
  mit UPnP-Fehlercode geloggt (und unter `raw.tr064_errors` gespeichert), die übrigen Werte werden
  weiter erfasst. Nur wenn `WANDSLInterfaceConfig#GetInfo` fehlschlägt, gilt die Abfrage als
  fehlgeschlagen. Weitere Codes: `401` Aktion nicht unterstützt (FRITZ!OS/Betriebsmodus, z. B.
  `WANPPPConnection` bei Betrieb an externem Modem – dann wird `WANIPConnection` genutzt), `501`
  Aktion fehlgeschlagen, `820` interner Fehler der Box. Nachstellen im Mock: `MOCK_TR064_DENY=DeviceInfo#GetInfo`
  oder `POST /mock/deny?actions=DeviceInfo%23GetInfo`.
- **„DSL-Synchronisation verloren“, obwohl die FRITZ!Box synchron ist / Status „Initializing“** –
  `WANDSLInterfaceConfig.NewStatus` ist auf manchen FRITZ!OS-Versionen bzw. im Modembetrieb unzuverlässig.
  Der Sync wird deshalb aus mehreren Quellen bewertet (Status, Sync-Rate > 0, `WANDSLLinkConfig.LinkStatus`,
  `WANCommonInterfaceConfig.PhysicalLinkStatus`, data.lua-Verbindungsdauer/-Rate); widersprüchliche Werte
  ändern den Zustand nicht, und ein Ausfall wird erst nach `DSL_DOWN_CONFIRM` Abfragen gemeldet. Der
  Box-Rohwert steht im Dashboard als „(Box: …)“ und in Berichten als „DSL-Status laut Box“.
- **„WANPPPConnection#GetInfo: … UPnPError 401 Invalid Action“** – die Box wählt sich nicht selbst ein
  (Modem-/Bridge-Betrieb, Einwahl z. B. auf der UDM). Mit `MODEM_ONLY=auto` wird das erkannt und still
  übersprungen; PPP-Ereignisse entfallen dann.
- **Fehlersuche mit Rohdaten** – `LOG_LEVEL=DEBUG` setzen und Container neu starten: jede TR-064-Antwort
  (`TR-064 Dienst#Aktion → HTTP …`), das data.lua-JSON (`data.lua dslStat: …`) und die Bewertung
  (`DSL-Sync-Bewertung: up (…)`) erscheinen im Log. Die letzte Abfrage komplett als JSON:
  `http://<docker-host>:8000/api/debug/last-poll` (Link im Seitenfuß).
- **„FRITZ!Box antwortet nicht auf TR-064“** – „Zugriff für Anwendungen zulassen“ aktiv? Port 49000 vom
  Docker-Host erreichbar (`curl http://192.168.178.1:49000/tr64desc.xml`)?
- **„Invalid HTTP request received.“ / „Ungültige HTTP-Anfrage(n) auf Port 8000“** – auf dem Port kam
  etwas an, das kein HTTP ist: fast immer ein `https://`-Aufruf (Browser mit automatischem HTTPS-Upgrade,
  Lesezeichen oder UniFi-Webhook mit `https://`) oder ein Port-Scan. Fritz!Analyze spricht nur
  `http://` – URLs prüfen; für HTTPS einen Reverse-Proxy davorschalten. Die Meldung ist harmlos und wird
  höchstens alle 10 Minuten (mit Zähler) geloggt.
- **CRC/ES/Profil fehlen** – data.lua-Login prüfen (Log-Meldung „data.lua nicht verfügbar“).
- **Webhook kommt nicht an** – LAN-IP statt Hostname verwenden, Firewall/VLAN-Regeln der UDM prüfen,
  Log mit `docker compose logs -f`.
