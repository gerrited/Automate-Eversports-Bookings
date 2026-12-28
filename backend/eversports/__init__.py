# backend/eversports/__init__.py
from backend.eversports.client import (
    PreparedBooking, book_prepared, book_session, cancel_booking, cancel_booking_by_ids,
    copy_prepared, eversports_login, fetch_upcoming_bookings, find_slot, join_waitlist, prepare_booking,
    _cancel_with_session, _resolve_facility_id,
)
from backend.eversports.errors import (
    AuthFailed, BookingRejected, EversportsError, MarkupDrift, PlatformError, SlotNotFound,
)
