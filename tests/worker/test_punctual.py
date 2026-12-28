import logging
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
import requests

from backend.eversports import AuthFailed, BookingRejected, PlatformError, PreparedBooking, SlotNotFound
from tests.worker.conftest import FakeClock
from worker.punctual import book_with_retry, wait_until

T = datetime(2026, 4, 10, 16, 0, tzinfo=timezone.utc)
OK = {"status": "success", "order_id": "o1"}
PREPARED = PreparedBooking(
    session=MagicMock(), facility_id="73041", target_date=date(2026, 4, 14),
    target_time="18:00", class_name="CrossFit", bookable_item_id="u1",
)


def _seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


@pytest.fixture
def book(mocker):
    """Lässt book_prepared die Ergebnisse der Reihe nach liefern; das letzte wiederholt sich."""

    def _book(clock, *outcomes) -> list[datetime]:
        calls: list[datetime] = []

        def fake(prepared):
            outcome = outcomes[min(len(calls), len(outcomes) - 1)]
            calls.append(clock.now())
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        mocker.patch("worker.punctual.book_prepared", side_effect=fake)
        return calls

    return _book


def test_wait_until_wartet_bis_zum_zeitpunkt():
    clock = FakeClock(T - _seconds(60))
    wait_until(T, clock)
    assert clock.now() == T


def test_wait_until_kehrt_sofort_zurueck_wenn_vorbei():
    clock = FakeClock(T + _seconds(1))
    wait_until(T, clock)
    assert clock.sleeps == []


def test_wait_until_schlaeft_nach_wenn_zu_frueh_geweckt():
    class EarlyClock(FakeClock):
        def sleep(self, seconds):
            super().sleep(seconds / 2 if seconds > 1 else seconds)

    clock = EarlyClock(T - _seconds(60))
    wait_until(T, clock)
    assert clock.now() >= T


def test_kein_versuch_vor_oeffnung(book):
    clock = FakeClock(T - _seconds(2))
    calls = book(clock, OK)
    assert book_with_retry(PREPARED, T, clock, "j1") == OK
    assert calls == [T]


def test_wiederholt_ablehnung_bis_erfolg(book):
    clock = FakeClock(T)
    calls = book(clock, BookingRejected("zu früh"), BookingRejected("zu früh"), OK)
    assert book_with_retry(PREPARED, T, clock, "j1") == OK
    assert calls == [T, T + _seconds(0.5), T + _seconds(1)]


def test_wiederholt_wenn_slot_noch_fehlt(book):
    clock = FakeClock(T)
    calls = book(clock, SlotNotFound("fehlt"), OK)
    assert book_with_retry(PREPARED, T, clock, "j1") == OK
    assert len(calls) == 2


def test_gibt_nach_20_sekunden_auf(book):
    clock = FakeClock(T)
    calls = book(clock, BookingRejected("zu früh"))
    with pytest.raises(BookingRejected, match="zu früh"):
        book_with_retry(PREPARED, T, clock, "j1")
    assert calls[-1] == T + _seconds(20)
    assert len(calls) == 26


@pytest.mark.parametrize("exc", [PlatformError("HTTP 500"), requests.Timeout(), AuthFailed("x")])
def test_andere_fehler_werden_nicht_wiederholt(book, exc):
    clock = FakeClock(T)
    calls = book(clock, exc)
    with pytest.raises(type(exc)):
        book_with_retry(PREPARED, T, clock, "j1")
    assert len(calls) == 1


def test_loggt_abstand_versuche_und_ablehnungstext(book, caplog):
    caplog.set_level(logging.INFO)
    clock = FakeClock(T)
    book(clock, BookingRejected("zu früh"), OK)
    book_with_retry(PREPARED, T, clock, "j1")
    assert "zu früh" in caplog.text
    assert "offset_ms=0" in caplog.text
    assert "attempts=2" in caplog.text
