# Pünktliche Buchung Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Der erste Warenkorb-Request geht pünktlich zur Öffnung des Buchungsfensters (T) raus, mit begrenzten Wiederholungen bei Ablehnung.

**Architecture:** Der CronJob startet eine Minute vor der Viertelstunde. Der Eversports-Client trennt Vorbereitung und Buchung, ein neues Modul `worker/punctual.py` übernimmt Warten und Wiederholen, `process_job()` verbindet beides mit dem Claim. Überfällige Jobs laufen weiter über `book_session()`.

**Tech Stack:** Python 3.13, SQLAlchemy, requests, pytest, Kubernetes CronJob

**Spec:** `docs/superpowers/specs/2026-12-28-puenktliche-buchung-design.md`

## Global Constraints

- Cron `14,29,44,59 * * * *`; Auswahl `next_run_at <= now + 90 s`.
- Kalender-Refresh T−5 s, Claim T−2 s, Buchung T, letzter Versuch spätestens T+20 s.
- Pause zwischen Versuchen: 0,5 s in den ersten 5 s nach T, danach 1 s.
- Wiederholt werden nur `BookingRejected` und `SlotNotFound`. Nie: Bestellung, HTTP-Fehler, Timeouts, `AuthFailed`.
- Ein `BookingLog`-Eintrag pro Termin, höchstens eine Fehlermail pro Empfänger.
- Eversports-Zugriffe nur in `backend/eversports/`, Textklassifikation nur in `classify.py`.
- Kein DB-Lock und keine offene DB-Session während der Vorbereitung und des Wartens bis T−2 s.
- Tests warten nie real: immer `FakeClock`.
- Testbefehl: `venv/bin/python -m pytest`.

## Review Focus

1. Login dauert länger als bis T: sofort buchen, nicht abbrechen (Task 4).
2. Refresh bei T−5 s schlägt fehl oder hängt: mit bekanntem Slot pünktlich buchen (Task 4).
3. Slot-ID ändert sich zwischen Vorbereitung und T: neue ID verwenden (Task 2).
4. Job mit `days_in_advance=0`: weiterhin „verpasst“, da T der Kursbeginn ist (Task 4).
5. Einmaliger Job über den pünktlichen Pfad: nach Erfolg gelöscht (Task 4).

---

### Task 1: Ablehnungen unterscheiden

**Files:**
- Modify: `backend/eversports/classify.py`, `backend/eversports/errors.py`, `backend/eversports/client.py`, `backend/eversports/__init__.py`
- Test: `tests/eversports/test_classify.py`, `tests/backend/test_booking_waitlist.py`

**Interfaces:**
- Produces: `class BookingRejected(PlatformError)`, exportiert aus `backend.eversports`

- [ ] **Step 1: Branch anlegen, Spec und Plan committen**

```bash
git switch -c feature/puenktliche-buchung
git add docs/superpowers
git commit -m "docs: Design und Plan für pünktliche Buchung"
```

- [ ] **Step 2: Tests schreiben**

In `test_classify.py` die Parameterliste von `test_ausgebucht` ergänzen:

```python
"The maximum number of participants has been reached.",
```

In `test_booking_waitlist.py` bei `test_book_session_raises_on_other_cart_errors` `PlatformError` durch `BookingRejected` ersetzen und importieren.

- [ ] **Step 3: Fehlschlag prüfen**

Run: `venv/bin/python -m pytest tests/eversports/test_classify.py tests/backend/test_booking_waitlist.py -v`
Expected: Importfehler für `BookingRejected`; der neue Klassifikationsfall liefert `UNKNOWN`.

- [ ] **Step 4: Umsetzen**

- `_FULL_KEYWORDS` um `"maximum number of participants"` ergänzen.
- `BookingRejected`: Eversports hat den Warenkorb ausdrücklich abgelehnt, es wurde nichts gebucht.
- `book_session()` wirft sie statt `PlatformError` bei `CartOutcome.UNKNOWN`. Der Text `Cart creation failed: …` bleibt.

- [ ] **Step 5: Tests ausführen, committen**

Run: `venv/bin/python -m pytest tests/eversports tests/backend -q`
Expected: PASS

```bash
git add backend tests
git commit -m "feat(eversports): abgelehnte Warenkörbe unterscheiden, Teilnehmerlimit als ausgebucht erkennen"
```

### Task 2: Vorbereitung und Buchung trennen

**Files:**
- Modify: `backend/eversports/client.py`, `backend/eversports/__init__.py`
- Test: `tests/eversports/test_client.py`

**Interfaces:**
- Consumes: `BookingRejected`
- Produces, alle exportiert aus `backend.eversports`:

```python
@dataclass
class PreparedBooking:
    session: requests.Session
    facility_id: str               # numerisch
    target_date: date
    target_time: str               # "HH:MM"
    class_name: str
    event_type: str | None = None
    bookable_item_id: str | None = None

def prepare_booking(email: str, password: str, target_date: date, target_time: str,
                    facility_id: str, class_name: str,
                    event_type: str | None = None) -> PreparedBooking
def find_slot(prepared: PreparedBooking, timeout: float = TIMEOUT) -> None
def book_prepared(prepared: PreparedBooking) -> dict
```

- [ ] **Step 1: Tests schreiben**

Hilfsfunktion `_prepared(session, **kw)` mit `facility_id="73041"`, `target_date=date(2026, 6, 16)`, `target_time="18:00"`, `class_name="CrossFit"`. Den Kalender-Mock aus dem bestehenden Test in `_calendar_response(uuid: str | None)` auslagern; `None` liefert einen leeren Kalender.

```python
def test_prepare_booking_sucht_noch_keinen_slot():
    # eversports_login gepatcht
    assert prepared.bookable_item_id is None
    session.get.assert_not_called()          # numerische facility_id

def test_prepare_booking_wirft_auth_failed():
    # eversports_login liefert None
    with pytest.raises(AuthFailed): ...

def test_find_slot_uebernimmt_geaenderte_id():
    # Kalender liefert erst "u1", dann "u2"; find_slot zweimal aufrufen
    assert prepared.bookable_item_id == "u2"
    assert prepared.event_type == "class"

def test_find_slot_verwirft_id_wenn_slot_fehlt():
    # bookable_item_id="u1", leerer Kalender
    with pytest.raises(SlotNotFound): ...
    assert prepared.bookable_item_id is None

def test_find_slot_behaelt_id_bei_netzwerkfehler():
    # bookable_item_id="u1", session.get wirft requests.Timeout
    with pytest.raises(requests.Timeout): ...
    assert prepared.bookable_item_id == "u1"

def test_find_slot_reicht_timeout_weiter():
    find_slot(prepared, timeout=3)
    assert session.get.call_args.kwargs["timeout"] == 3

def test_book_prepared_mit_bekanntem_slot_ruft_keinen_kalender_ab():
    # _gql gepatcht: Cart "c1", dann Order "o1"
    assert result["status"] == BookingStatus.SUCCESS
    assert result["order_id"] == "o1"
    session.get.assert_not_called()

def test_book_prepared_sucht_fehlenden_slot():
    # bookable_item_id=None, Kalender liefert "u1"
    assert result["status"] == BookingStatus.SUCCESS
    session.get.assert_called_once()

def test_book_prepared_order_fehler_ist_nicht_wiederholbar():
    # Cart "c1", Order liefert ExpectedErrors mit "Payment failed"
    with pytest.raises(PlatformError) as exc: ...
    assert not isinstance(exc.value, BookingRejected)
```

- [ ] **Step 2: Fehlschlag prüfen**

Run: `venv/bin/python -m pytest tests/eversports/test_client.py -v`
Expected: Importfehler für die neuen Namen.

- [ ] **Step 3: `book_session()` aufteilen**

- `prepare_booking`: Login und Studio-ID.
- `find_slot`: Kalendersuche mit bestehender Typ-Reihenfolge. Setzt ID und `event_type` erst bei Treffer. Nur `SlotNotFound` löscht eine vorhandene ID.
- `book_prepared`: ruft `find_slot` nur ohne ID auf, danach Warenkorb, ggf. Warteliste, Bestellung. Rückgabeformat wie heute.
- `book_session`: gleiche Signatur, nur noch `book_prepared(prepare_booking(...))`.

- [ ] **Step 4: Tests ausführen, committen**

Run: `venv/bin/python -m pytest tests/eversports tests/backend -q`
Expected: PASS, bestehende `book_session`-Tests ohne weitere Änderung.

```bash
git add backend tests
git commit -m "refactor(eversports): Vorbereitung und Buchung trennen"
```

### Task 3: Warten und Wiederholen

**Files:**
- Create: `worker/punctual.py`, `tests/worker/test_punctual.py`
- Modify: `tests/worker/conftest.py`

**Interfaces:**
- Consumes: `PreparedBooking`, `book_prepared`, `BookingRejected`, `SlotNotFound`
- Produces:

```python
LOOKAHEAD = timedelta(seconds=90)
REFRESH_LEAD = timedelta(seconds=5)
CLAIM_LEAD = timedelta(seconds=2)
RETRY_WINDOW = timedelta(seconds=20)
FAST_RETRY_WINDOW = timedelta(seconds=5)
REFRESH_TIMEOUT = 3

class Clock:
    def now(self) -> datetime          # UTC-aware
    def sleep(self, seconds: float) -> None

def wait_until(moment: datetime, clock: Clock) -> None
def book_with_retry(prepared: PreparedBooking, opens_at: datetime, clock: Clock, job_id: str) -> dict
```

In `conftest.py`: `FakeClock(Clock)` mit `FakeClock(start: datetime)`; `sleep()` stellt die Uhr vor und merkt sich die Werte in `sleeps: list[float]`.

- [ ] **Step 1: Tests schreiben**

`T = datetime(2026, 4, 10, 16, 0, tzinfo=timezone.utc)`, `worker.punctual.book_prepared` gepatcht. Der Mock notiert `clock.now()` je Aufruf in `calls`.

```python
def test_wait_until_wartet_bis_zum_zeitpunkt():       # Start T-60s
    assert clock.now() == T

def test_wait_until_kehrt_sofort_zurueck_wenn_vorbei():
    assert clock.sleeps == []

def test_kein_versuch_vor_oeffnung():                 # Start T-2s, sofort Erfolg
    assert calls == [T]

def test_wiederholt_ablehnung_bis_erfolg():           # zweimal BookingRejected, dann Erfolg
    assert calls == [T, T + timedelta(seconds=0.5), T + timedelta(seconds=1)]

def test_wiederholt_wenn_slot_noch_fehlt():           # SlotNotFound, dann Erfolg
    assert len(calls) == 2

def test_gibt_nach_20_sekunden_auf():                 # immer BookingRejected("zu früh")
    with pytest.raises(BookingRejected, match="zu früh"): ...
    assert calls[-1] == T + timedelta(seconds=20)
    assert len(calls) == 26                           # 0..5 s: 11 Versuche, 6..20 s: 15

@pytest.mark.parametrize("exc", [PlatformError("HTTP 500"), requests.Timeout(), AuthFailed("x")])
def test_andere_fehler_werden_nicht_wiederholt(exc):
    assert len(calls) == 1

def test_loggt_abstand_versuche_und_ablehnungstext(caplog):  # BookingRejected("zu früh"), dann Erfolg
    assert "zu früh" in caplog.text
    assert "offset_ms=0" in caplog.text
    assert "attempts=2" in caplog.text
```

- [ ] **Step 2: Fehlschlag prüfen**

Run: `venv/bin/python -m pytest tests/worker/test_punctual.py -v`
Expected: `ModuleNotFoundError: worker.punctual`

- [ ] **Step 3: `worker/punctual.py` umsetzen**

- `wait_until` prüft nach jedem Schlaf erneut, damit nie zu früh gebucht wird.
- Ein weiterer Versuch erfolgt nur, wenn er spätestens bei T+20 s beginnt. Sonst wird die letzte Ausnahme weitergereicht.
- `offset_ms` ist der Abstand des ersten Versuchs zu T. Die Abschlusszeile mit `offset_ms` und `attempts` erscheint bei Erfolg und Fehler.

- [ ] **Step 4: Tests ausführen, committen**

Run: `venv/bin/python -m pytest tests/worker/test_punctual.py -v`
Expected: PASS

```bash
git add worker/punctual.py tests/worker
git commit -m "feat(worker): pünktlich buchen und Ablehnungen begrenzt wiederholen"
```

### Task 4: Worker auf Vorlauf umstellen

**Files:**
- Modify: `worker/worker.py`
- Test: `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: alles aus Task 2 und 3
- Produces: `process_job(job_id, now, session_factory, admin_emails, clock=None)` und `run(now, session_factory=None, clock=None)`; `None` heißt `Clock()`

- [ ] **Step 1: Tests schreiben**

Start ist 17:59 Berlin, T ist `DEFAULT_NEXT_RUN`. `prepare_booking` und `find_slot` in `worker.worker` patchen, `book_prepared` in `worker.punctual`. Änderungen während des Wartens löst ein Seiteneffekt in `find_slot` über eine eigene Session aus.

```python
def test_vorlauf_bucht_puenktlich_und_genau_einmal():
    # run() mit 17:59, danach run() mit 18:14
    assert calls == [T]
    assert log.target_date == date(2026, 4, 14)
    assert next_run_at == _utc(datetime(2026, 4, 17, 18, 0))

def test_job_jenseits_des_vorlaufs_bleibt_liegen():     # T = now + 91 s
    prepare.assert_not_called()

@pytest.mark.parametrize("change", ["deleted", "disabled", "moved", "user_inactive"])
def test_aenderung_waehrend_des_wartens_verhindert_buchung(change):
    book.assert_not_called()
    assert db_session.query(BookingLog).count() == 0

def test_geaenderter_kurs_wird_neu_vorbereitet():       # class_name → "Yoga"
    assert prepare.call_count == 2
    assert prepare.call_args.kwargs["class_name"] == "Yoga"

def test_fehlgeschlagene_vorbereitung_wird_ab_t_wiederholt():  # erst Timeout, dann ok
    assert prepare_times[1] == T
    assert log.status == "success"

def test_langsamer_login_bucht_sofort():                # prepare stellt Uhr auf T+3s
    assert calls == [T + timedelta(seconds=3)]

def test_refresh_fehler_verhindert_buchung_nicht():     # zweiter find_slot-Aufruf: Timeout
    assert find_slot.call_args.kwargs["timeout"] == 3
    assert calls == [T]

def test_vorlauf_ohne_vorlauftage_gilt_als_verpasst():  # days=0, Kurs Freitag (weekday=4)
    book.assert_not_called()
    assert "verpasst" in log.message.lower()

def test_einmaliger_job_wird_nach_puenktlicher_buchung_geloescht():
    assert db_session.query(BookingJob).count() == 0

def test_dauerhafte_ablehnung_ergibt_ein_log_und_eine_mail():
    assert db_session.query(BookingLog).count() == 1
    send_failure.assert_called_once()
```

- [ ] **Step 2: Fehlschlag prüfen**

Run: `venv/bin/python -m pytest tests/worker/test_worker.py -v`
Expected: neue Tests scheitern am unbekannten Parameter `clock`, bestehende bleiben grün.

- [ ] **Step 3: Umsetzen**

1. `run()` wählt mit `now_utc + LOOKAHEAD` aus und reicht `clock` weiter.
2. Vor dem Claim liest `process_job()` Job und Nutzer in einer kurzen Session. Bei `now < next_run_at <= now + LOOKAHEAD`: Werte merken, Session schließen, `prepare_booking`, `find_slot`, bei T−5 s `find_slot(timeout=REFRESH_TIMEOUT)`, dann bis T−2 s warten. Ist T−5 s schon vorbei, entfällt der Refresh. Fehler nur loggen; nach gescheitertem `find_slot` bleibt die Vorbereitung erhalten.
3. Nach dem Claim ohne Buchung und ohne Weiterschalten beenden, wenn der Nutzer inaktiv ist oder ein noch nicht fälliges `next_run_at` vom gemerkten Wert abweicht bzw. keiner gemerkt wurde.
4. Danach überall `max(now, scheduled_at)` statt `now` verwenden, auch in `advance()` und bei der Prüfung auf verpasste Läufe.
5. Pünktlicher Pfad: Fehlt die Vorbereitung oder weichen `facility_id` oder `class_name` ab, bis T warten und `prepare_booking` erneut aufrufen. Dann `book_with_retry`. Überfällige Jobs nutzen unverändert `book_session`.
6. Ergebnis, Logs und Mails laufen für beide Pfade durch den bestehenden Code.

- [ ] **Step 4: Tests ausführen, committen**

Run: `venv/bin/python -m pytest tests/worker -q`
Expected: PASS

```bash
git add worker tests/worker
git commit -m "feat(worker): Buchungen vor der Öffnung vorbereiten"
```

### Task 5: Mehr parallele Buchungen

**Files:**
- Modify: `worker/worker.py`, `backend/db.py`
- Test: `tests/worker/test_worker.py`, `tests/backend/test_db.py` (neu)

**Interfaces:**
- Produces: `MAX_WORKERS = 30`, `backend.db.configure_pool(pool_size: int) -> None`

- [ ] **Step 1: Tests schreiben**

`test_max_workers_is_10` durch `test_max_workers_is_30` ersetzen. Neu:

```python
def test_elf_jobs_warten_gleichzeitig():
    # process_job gepatcht: threading.Barrier(11).wait(timeout=5), Ergebnis notieren
    assert len(passed) == 11

def test_anstehende_jobs_vor_ueberfaelligen():
    # MAX_WORKERS auf 1 gepatcht, process_job notiert IDs
    assert order == ["upcoming", "overdue"]

# tests/backend/test_db.py; create_engine und _engine per monkeypatch ersetzt
def test_configure_pool_gilt_fuer_postgres():
    configure_pool(30)
    assert create_engine.call_args.kwargs["pool_size"] == 30

def test_configure_pool_laesst_sqlite_unveraendert():
    assert "pool_size" not in create_engine.call_args.kwargs
```

- [ ] **Step 2: Fehlschlag prüfen**

Run: `venv/bin/python -m pytest tests/worker/test_worker.py tests/backend/test_db.py -v`
Expected: Die neuen Tests scheitern.

- [ ] **Step 3: Umsetzen**

`configure_pool()` merkt sich die Größe für `_get_engine()`. Nur `main()` im Worker ruft `configure_pool(MAX_WORKERS)` vor `run()` auf, das Backend behält seinen Standardpool. `run()` sortiert anstehende Jobs vor überfällige.

- [ ] **Step 4: Tests ausführen, committen**

Run: `venv/bin/python -m pytest tests -q`
Expected: PASS

```bash
git add backend/db.py worker tests
git commit -m "feat(worker): bis zu 30 Buchungen parallel ausführen"
```

### Task 6: Zeitplan und Dokumentation

**Files:**
- Modify: `k8s/worker-cronjob.yaml`, `worker/worker.py` (Docstring), `README.md`, `CLAUDE.md`, `docs/adr/001-three-container-architecture.md`, `docs/adr/004-worker-scheduling-and-idempotency.md`

- [ ] **Step 1: Cron ändern**

`schedule: "14,29,44,59 * * * *"`. `concurrencyPolicy: Forbid` bleibt.

- [ ] **Step 2: Dokumentation anpassen**

- README, `CLAUDE.md`, ADR-001, Docstring: neuer Zeitplan. README zusätzlich: Ablauf des Workers und die Deployment-Reihenfolge „erst Worker-Image, dann Manifest“ samt Folge bei Vertauschung (rund 14 Minuten zu spät).
- `CLAUDE.md`, Scheduling: Vorlauf von 90 s, Claim bei T−2 s, `compute_next_run(after=max(now, scheduled_at))`. „Genau einmal versucht“ präzisieren: ein Versuch umfasst Wiederholungen bis T+20 s, nie der Bestellung.
- ADR-004: datierter Nachtrag mit Entscheidung und Verweis auf die Spec.

- [ ] **Step 3: Prüfen**

Run: `git grep -nF '*/15' -- README.md CLAUDE.md k8s docs/adr worker`
Expected: höchstens Treffer im historischen Teil von ADR-004.

Run: `venv/bin/python -m pytest tests -q`
Expected: PASS. Die CI prüft auf dem Pull Request zusätzlich gegen PostgreSQL.

- [ ] **Step 4: Committen**

```bash
git add k8s worker README.md CLAUDE.md docs/adr
git commit -m "feat(k8s): Worker eine Minute vor der Buchungsöffnung starten"
```

## Nach dem Merge

1. Warten, bis das neue Worker-Image gebaut ist, dann `kubectl apply -f k8s/worker-cronjob.yaml`.
2. Nach dem ersten echten Lauf `offset_ms`, `attempts` und Ablehnungstexte im Worker-Log prüfen. Ist der Text für „zu früh“ bekannt, die Wiederholregel eingrenzen.
