# Pünktliche Buchung – Design

**Datum:** 2026-12-28
**Status:** Freigegeben

## Warum

Beliebte Kurse können wenige Sekunden nach Öffnung des Buchungsfensters voll sein. Der Worker startet heute erst zum Öffnungszeitpunkt T und muss dann noch Pod-Start, Login und Kurssuche erledigen. Bei 10 Sekunden Verzögerung ist der Platz unter Umständen weg.

## Ziele

- Der erste Warenkorb-Request geht innerhalb weniger 100 ms nach T raus.
- Ein minimal zu früher Versuch kostet nicht die Buchung.
- Die Verzögerung ist im Log ablesbar.

## Nicht-Ziele

- Pünktlichkeit für Zeiten außerhalb des Viertelstundenrasters (z. B. 18:10). Sie laufen wie bisher beim nächsten Cron-Lauf.
- Änderungen an „Jetzt buchen“ oder am Legacy-Skript `cronjob/book.py`.

**Darf nicht passieren:** Doppelbuchungen, doppelte Läufe für denselben Termin, ungebremste Anfragen an Eversports.

## Ansätze

1. **Cron startet früher, Worker bereitet vor und wartet bis T (gewählt).** Beseitigt Pod-Start, Login und Kurssuche aus der kritischen Zeit. Die Architektur bleibt erhalten.
2. **Dauerhaft laufender Worker.** Ermöglicht beliebige Uhrzeiten, braucht aber Überwachung und einen neuen Betriebsmodus. Ohne Vorbereitung spart er nur den Pod-Start.
3. **Nur den bestehenden Ablauf beschleunigen.** Kleine Änderung, Pod-Start und Login bleiben aber in der kritischen Zeit.

## Ablauf

| Zeitpunkt | Schritt |
|---|---|
| T−60 s | Cron startet (`14,29,44,59 * * * *`). Der Worker wählt Jobs mit `next_run_at <= now + 90 s`. |
| direkt danach | Login, Studio-ID und Kurssuche, ohne DB-Lock |
| T−5 s | Kalender erneut abrufen: bestätigt den Slot und hält die Verbindung warm |
| T−2 s | Job per `FOR UPDATE SKIP LOCKED` claimen und neu prüfen |
| T | Warenkorb anlegen, dann bestellen |
| bis T+20 s | Bei Ablehnung wiederholen: 5 s lang alle 0,5 s, danach jede Sekunde |

Bereits überfällige Jobs laufen sofort, wie bisher.

## Regeln

**Wiederholungen**
- Der Fehlertext für „noch nicht buchbar“ ist nicht bekannt. Deshalb wird jede nicht klassifizierte, ausdrückliche Ablehnung beim Anlegen des Warenkorbs wiederholt, ebenso „Kurs nicht gefunden“. Die Originaltexte werden geloggt, damit sich die Regel später eingrenzen lässt.
- Nicht wiederholt werden: bereits gebucht, ausgebucht (→ Warteliste), falsche Zugangsdaten, HTTP-Fehler und Timeouts.
- Die Bestellung wird nie wiederholt. Bei kostenlosen Kursen kann schon der Warenkorb die Buchung sein, daher auch dort keine Wiederholung bei unklarem Ausgang.
- Alle Wiederholungen zählen als ein Versuch: ein `BookingLog`-Eintrag, höchstens eine Fehlermail pro Empfänger.

**Ausgebucht erkennen**
- „The maximum number of participants has been reached.“ wird in `classify.py` als ausgebucht eingestuft, mit Test. Live beobachtet wurde der Text bei einem Konto, das schon auf der Warteliste stand. Ohne diese Änderung würde der Worker hier 20 s lang wiederholen, statt der Warteliste beizutreten.

**Scheduling**
- Nächster Lauf: `compute_next_run(after=max(now, scheduled_at))`. Mit `now` allein würde derselbe Termin erneut eingeplant.
- Beim Claim werden Job und Nutzer neu gelesen. Ist der Job gelöscht, deaktiviert oder verschoben oder der Nutzer inaktiv, wird nicht gebucht. Haben sich Kurs oder Studio geändert, wird die Vorbereitung verworfen und der volle Ablauf ausgeführt.
- Schlägt die Vorbereitung fehl, läuft ab T der volle Ablauf.

**Parallelität**
- Wartende Jobs belegen Threads. Bei heute 10 Threads käme der elfte Job zu spät. Neu: 30 Threads mit passendem DB-Pool im Worker, anstehende Jobs vor überfälligen.

**Codegrenzen**
- `backend/eversports/` bietet Vorbereitung und Buchung als getrennte Schritte an. `book_session()` bleibt als Kombination beider bestehen.
- Warten und Claimen liegen im Worker. Uhr und Warten sind in Tests ersetzbar.

## Auswirkungen

- Push-Erinnerungen kommen bis zu eine Minute früher. Das Fenster bleibt 15 Minuten lang und lückenlos.
- Wird ein Job in der letzten Minute vor T angelegt oder reaktiviert, übernimmt ihn erst der nächste Lauf.
- **Deployment-Reihenfolge:** erst das neue Worker-Image, dann das CronJob-Manifest. Umgekehrt würde das alte Image Jobs rund 14 Minuten zu spät ausführen.
- ADR-004, README und `CLAUDE.md` werden angepasst.

## Prüfung

- Tests: kein Warenkorb-Request vor T, Wiederholung bis Erfolg, Abbruch nach 20 s, keine Wiederholung der Bestellung, kein doppelter Lauf, Änderung oder Löschung während des Wartens, fehlgeschlagene Vorbereitung, mehr als 10 gleichzeitige Jobs.
- Im Betrieb: Der Worker loggt pro Job den Abstand des ersten Versuchs zu T, die Anzahl der Versuche und die Ablehnungstexte.

## Offen für die Umsetzung

Namen, Aufteilung der Funktionen und Struktur der vorbereiteten Daten.
