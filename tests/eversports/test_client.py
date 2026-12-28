from datetime import date
from unittest.mock import MagicMock, patch

import pytest
import requests

from backend.core.status import BookingStatus
from backend.eversports import PreparedBooking, book_prepared, copy_prepared, find_slot, prepare_booking
from backend.eversports.client import book_session, eversports_login
from backend.eversports.errors import AuthFailed, BookingRejected, PlatformError, SlotNotFound


def _gql_response(payload: dict) -> MagicMock:
    resp = MagicMock(ok=True)
    resp.json.return_value = {"data": payload}
    return resp


def _calendar_response(uuid: str | None) -> MagicMock:
    slot = (
        f'<li data-uuid="{uuid}"><div class="session-time">18:00</div>'
        '<div class="session-name">CrossFit</div></li>'
    ) if uuid else ""
    resp = MagicMock(ok=True)
    resp.json.return_value = {"data": {"html": f'<ul><h3 data-day="2026-06-16"></h3>{slot}</ul>'}}
    return resp


def _prepared(session, **kw) -> PreparedBooking:
    return PreparedBooking(**{
        "session": session, "facility_id": "73041", "target_date": date(2026, 6, 16),
        "target_time": "18:00", "class_name": "CrossFit", **kw,
    })


def _prepare():
    return prepare_booking(email="a@b.com", password="pw", target_date=date(2026, 6, 16),
                           target_time="18:00", facility_id="73041", class_name="CrossFit")


CART_OK = {"createCartFromEventBookableItem": {"__typename": "Cart", "id": "c1"}}
ORDER_OK = {"createOrderFromCart": {"__typename": "Order", "id": "o1"}}


def test_login_fehlschlag_liefert_none():
    session = MagicMock()
    session.post.return_value = _gql_response(
        {"credentialLogin": {"__typename": "ExpectedErrors", "errors": []}}
    )
    with patch("backend.eversports.client.requests.Session", return_value=session):
        assert eversports_login("a@b.com", "falsch") is None


def test_book_session_klassifiziert_ausgebucht_als_waitlist():
    session = MagicMock()
    session.get.return_value = _calendar_response("u1")
    session.post.side_effect = [
        _gql_response({"credentialLogin": {"__typename": "AuthResult", "apiToken": "t",
                                           "user": {"id": "ev-1", "profilePicture": None}}}),
        _gql_response({"createCartFromEventBookableItem": {
            "__typename": "ExpectedErrors", "errors": [{"message": "Diese Klasse ist ausgebucht"}]}}),
        _gql_response({"addToWaitingList": {"__typename": "WaitingList", "id": "u1"}}),
    ]
    with patch("backend.eversports.client.requests.Session", return_value=session):
        result = book_session(email="a@b.com", password="pw", target_date=date(2026, 6, 16),
                              target_time="18:00", facility_id="73041", class_name="CrossFit",
                              event_type="class")
    assert result["status"] == BookingStatus.WAITLIST


# --- prepare_booking / find_slot / book_prepared ---

def test_prepare_booking_sucht_noch_keinen_slot():
    session = MagicMock()
    with patch("backend.eversports.client.eversports_login", return_value={"session": session}):
        prepared = _prepare()
    assert prepared.bookable_item_id is None
    session.get.assert_not_called()


def test_prepare_booking_wirft_auth_failed():
    with patch("backend.eversports.client.eversports_login", return_value=None):
        with pytest.raises(AuthFailed):
            _prepare()


def test_find_slot_uebernimmt_geaenderte_id():
    session = MagicMock()
    session.get.side_effect = [_calendar_response("u1"), _calendar_response("u2")]
    prepared = _prepared(session)
    find_slot(prepared)
    assert prepared.bookable_item_id == "u1"
    find_slot(prepared)
    assert prepared.bookable_item_id == "u2"
    assert prepared.event_type == "class"


def test_find_slot_verwirft_id_wenn_slot_fehlt():
    session = MagicMock()
    session.get.return_value = _calendar_response(None)
    prepared = _prepared(session, bookable_item_id="u1")
    with pytest.raises(SlotNotFound):
        find_slot(prepared)
    assert prepared.bookable_item_id is None


def test_find_slot_behaelt_id_bei_netzwerkfehler():
    session = MagicMock()
    session.get.side_effect = requests.Timeout()
    prepared = _prepared(session, bookable_item_id="u1")
    with pytest.raises(requests.Timeout):
        find_slot(prepared)
    assert prepared.bookable_item_id == "u1"


def test_find_slot_reicht_timeout_weiter():
    session = MagicMock()
    session.get.return_value = _calendar_response("u1")
    find_slot(_prepared(session), timeout=3)
    assert session.get.call_args.kwargs["timeout"] == 3


def test_book_prepared_mit_bekanntem_slot_ruft_keinen_kalender_ab():
    session = MagicMock()
    prepared = _prepared(session, bookable_item_id="u1", event_type="class")
    with patch("backend.eversports.client._gql", side_effect=[CART_OK, ORDER_OK]):
        result = book_prepared(prepared)
    assert result["status"] == BookingStatus.SUCCESS
    assert result["order_id"] == "o1"
    session.get.assert_not_called()


def test_book_prepared_sucht_fehlenden_slot():
    session = MagicMock()
    session.get.return_value = _calendar_response("u1")
    with patch("backend.eversports.client._gql", side_effect=[CART_OK, ORDER_OK]):
        result = book_prepared(_prepared(session))
    assert result["status"] == BookingStatus.SUCCESS
    session.get.assert_called_once()


def test_book_prepared_order_fehler_ist_nicht_wiederholbar():
    order_error = {"createOrderFromCart": {"__typename": "ExpectedErrors", "errors": [{"message": "Payment failed"}]}}
    with patch("backend.eversports.client._gql", side_effect=[CART_OK, order_error]):
        with pytest.raises(PlatformError) as exc:
            book_prepared(_prepared(MagicMock(), bookable_item_id="u1"))
    assert not isinstance(exc.value, BookingRejected)


def test_copy_prepared_teilt_weder_session_noch_slot():
    session = requests.Session()
    session.headers["X-Test"] = "1"
    session.cookies.set("sid", "abc")
    original = _prepared(session, bookable_item_id="u1")
    copy = copy_prepared(original)
    copy.bookable_item_id = "u2"
    assert original.bookable_item_id == "u1"
    assert copy.session is not session
    assert copy.session.headers["X-Test"] == "1"
    assert copy.session.cookies.get("sid") == "abc"
