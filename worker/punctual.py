"""Pünktliches Buchen: bis zur Öffnung des Buchungsfensters warten und Ablehnungen begrenzt wiederholen."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from backend.eversports import BookingRejected, PreparedBooking, SlotNotFound, book_prepared

log = logging.getLogger(__name__)

# Jobs, die innerhalb dieser Spanne fällig werden, übernimmt der laufende Worker
LOOKAHEAD = timedelta(seconds=90)
# Kalender kurz vor der Öffnung erneut abrufen: bestätigt den Slot, hält die Verbindung warm
REFRESH_LEAD = timedelta(seconds=5)
REFRESH_TIMEOUT = 3
# Erst jetzt wird der Job in der DB gelockt
CLAIM_LEAD = timedelta(seconds=2)

RETRY_WINDOW = timedelta(seconds=20)
FAST_RETRY_WINDOW = timedelta(seconds=5)
FAST_RETRY_DELAY = timedelta(seconds=0.5)
SLOW_RETRY_DELAY = timedelta(seconds=1)


class Clock:
    """Systemuhr; in Tests ersetzbar."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def wait_for(self, event: threading.Event, seconds: float) -> bool:
        """False, wenn das Ereignis nicht innerhalb der Frist eintritt."""
        return event.wait(max(0, seconds))


def wait_until(moment: datetime, clock: Clock) -> None:
    """Kehrt nie vor `moment` zurück, auch wenn sleep() zu früh endet."""
    while (remaining := (moment - clock.now()).total_seconds()) > 0:
        clock.sleep(remaining)


def book_with_retry(prepared: PreparedBooking, opens_at: datetime, clock: Clock, job_id: str) -> dict:
    """Bucht ab `opens_at` und wiederholt, solange Eversports ausdrücklich ablehnt.

    Alle anderen Fehler (HTTP, Timeout, Bestellung) werden sofort weitergereicht:
    Dort ist unklar, ob bereits gebucht wurde.
    """
    wait_until(opens_at, clock)
    offset_ms = round((clock.now() - opens_at).total_seconds() * 1000)
    attempts = 0
    try:
        while True:
            attempts += 1
            try:
                return book_prepared(prepared)
            except (BookingRejected, SlotNotFound) as exc:
                log.warning("Job %s: Versuch %d abgelehnt — %s", job_id, attempts, exc)
                now = clock.now()
                delay = FAST_RETRY_DELAY if now < opens_at + FAST_RETRY_WINDOW else SLOW_RETRY_DELAY
                if now + delay > opens_at + RETRY_WINDOW:
                    raise
                clock.sleep(delay.total_seconds())
    finally:
        log.info("Job %s: offset_ms=%d attempts=%d", job_id, offset_ms, attempts)
