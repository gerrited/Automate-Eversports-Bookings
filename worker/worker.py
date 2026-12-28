"""
Booking worker — runs as a Kubernetes CronJob one minute before every quarter hour.
Prepares bookings that are about to open, books them on time and catches up on overdue ones.
"""
from __future__ import annotations

import logging
import sys
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import or_
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.db import SessionLocal, configure_pool
from backend.models.booking_job import BookingJob
from backend.models.booking_log import BookingLog
from backend.models.user import User
from backend.core.encryption import decrypt
from backend.core.status import BookingStatus
from backend.eversports import (
    PreparedBooking, SlotNotFound, book_session, cancel_booking, copy_prepared, fetch_upcoming_bookings,
    find_slot, prepare_booking,
)
from backend.core.heartbeat import record_finish, record_start
from backend.core.schedule import class_date_for_run, compute_next_run
from worker.email import send_booking_failure_email, send_admin_booking_failure_email, send_debug_cancel_failure_email, send_waitlist_notification
from backend.models.push_subscription import PushSubscription
from worker.notifications import send_push_notifications
from worker.punctual import (
    CLAIM_LEAD, LOOKAHEAD, REFRESH_LEAD, REFRESH_TIMEOUT, Clock, book_with_retry, wait_until,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)

BERLIN = ZoneInfo("Europe/Berlin")
MAX_WORKERS = 30


def _normalize_now(now: datetime) -> datetime:
    """Naive Zeitangaben werden als Europe/Berlin interpretiert."""
    return now.replace(tzinfo=BERLIN) if now.tzinfo is None else now


def _as_utc(dt: datetime) -> datetime:
    """DB-Werte normalisieren: SQLite liefert naive Datetimes (gespeichert als UTC)."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def already_booked(db: Session, job: BookingJob, target_date: date) -> bool:
    """True if a terminal log (success or waitlist) already exists for this job + date."""
    return (
        db.query(BookingLog)
        .filter(
            BookingLog.job_id == job.id,
            BookingLog.target_date == target_date,
            BookingLog.status.in_(["success", "waitlist"]),
        )
        .first()
        is not None
    )


def _booking_args(job: BookingJob, user: User, password: str, target_date: date) -> dict:
    return {
        "email": user.email,
        "password": password,
        "target_date": target_date,
        "target_time": job.target_time.strftime("%H:%M"),
        "facility_id": job.facility_id,
        "class_name": job.class_name,
        "event_type": job.event_type,
    }


@dataclass
class _UpcomingRun:
    """Vor der Öffnung vorbereiteter Lauf samt der Buchungsdaten, für die er gilt."""

    scheduled_at: datetime
    booking_args: dict | None = None
    prepared: PreparedBooking | None = None

    def matches(self, booking_args: dict) -> bool:
        """False, wenn sich der gewünschte Kurs während des Wartens geändert hat."""
        return self.booking_args is not None and all(
            self.booking_args[key] == booking_args[key]
            for key in ("target_date", "target_time", "facility_id", "class_name")
        )


def _refresh_slot(prepared: PreparedBooking, deadline: datetime, clock: Clock, job_id: str) -> PreparedBooking:
    """Ruft den Kalender erneut ab, wartet darauf aber höchstens bis `deadline`.

    Das Timeout von requests gilt nur pro Lesevorgang. Deshalb läuft der Abruf in
    einem eigenen Thread auf einer Kopie; kommt er zu spät, bleibt `prepared` gültig.
    """
    candidate = copy_prepared(prepared)
    done = threading.Event()
    errors: list[Exception] = []

    def refresh() -> None:
        try:
            find_slot(candidate, timeout=REFRESH_TIMEOUT)
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    threading.Thread(target=refresh, daemon=True).start()
    if not clock.wait_for(done, (deadline - clock.now()).total_seconds()):
        log.warning("Job %s: Kalender-Refresh zu langsam, nutze bekannten Slot", job_id)
        return prepared
    if errors:
        log.warning("Job %s: Kalender-Refresh fehlgeschlagen — %s", job_id, errors[0])
        if not isinstance(errors[0], SlotNotFound):
            return prepared
    return candidate


def _prepare_upcoming(job_id: str, now: datetime, session_factory, clock: Clock) -> _UpcomingRun | None:
    """Bereitet einen gleich fälligen Job vor und kehrt kurz vor der Öffnung zurück.

    None, wenn der Job nicht im Vorlauf liegt. Fehler werden nur geloggt: Der
    Aufrufer holt die Vorbereitung dann zur Öffnung nach. Während des Wartens
    ist weder eine DB-Session offen noch der Job gelockt.
    """
    db = session_factory()
    try:
        job = db.query(BookingJob).filter(BookingJob.id == job_id, BookingJob.enabled.is_(True)).first()
        if job is None or job.next_run_at is None:
            return None
        scheduled_at = _as_utc(job.next_run_at)
        if not now < scheduled_at <= now + LOOKAHEAD:
            return None
        upcoming = _UpcomingRun(scheduled_at)
        try:
            user = db.query(User).filter(User.id == job.user_id).one()
            password = decrypt(user.encrypted_password, aad=user.eversports_user_id)
            upcoming.booking_args = _booking_args(job, user, password, class_date_for_run(scheduled_at, job.days_in_advance))
        except Exception as exc:
            log.warning("Job %s: Vorbereitung fehlgeschlagen — %s", job_id, exc)
    finally:
        db.close()

    if upcoming.booking_args is not None:
        try:
            upcoming.prepared = prepare_booking(**upcoming.booking_args)
            find_slot(upcoming.prepared)
        except Exception as exc:
            log.warning("Job %s: Vorbereitung fehlgeschlagen — %s", job_id, exc)

    refresh_at = scheduled_at - REFRESH_LEAD
    if upcoming.prepared is not None and clock.now() < refresh_at:
        wait_until(refresh_at, clock)
        upcoming.prepared = _refresh_slot(upcoming.prepared, scheduled_at - CLAIM_LEAD, clock, job_id)

    wait_until(scheduled_at - CLAIM_LEAD, clock)
    return upcoming


def _book_upcoming(job: BookingJob, booking_args: dict, upcoming: _UpcomingRun, clock: Clock) -> dict:
    prepared = upcoming.prepared if upcoming.matches(booking_args) else None
    if prepared is None:
        wait_until(upcoming.scheduled_at, clock)
        prepared = prepare_booking(**booking_args)
    return book_with_retry(prepared, upcoming.scheduled_at, clock, job.id)


def process_job(
    job_id: str, now: datetime, session_factory, admin_emails: list[str], clock: Clock | None = None,
) -> None:
    """Processes a single booking job in its own DB session. Designed to run in a thread.

    Überfällige Jobs laufen sofort, gleich fällige werden vorbereitet und
    pünktlich zur Öffnung gebucht.
    """
    now = _normalize_now(now)
    clock = clock or Clock()
    upcoming = _prepare_upcoming(job_id, now, session_factory, clock)
    db = session_factory()
    try:
        # Claim per Row-Lock: parallele Worker überspringen gelockte Jobs
        # (SKIP LOCKED greift auf PostgreSQL; SQLite kennt kein FOR UPDATE)
        job = (
            db.query(BookingJob)
            .filter(BookingJob.id == job_id, BookingJob.enabled.is_(True))
            .with_for_update(skip_locked=True)
            .first()
        )
        if job is None:
            log.info("Job %s: nicht gefunden, deaktiviert oder von anderem Worker gelockt", job_id)
            return

        def advance() -> None:
            job.next_run_at = compute_next_run(job.weekday, job.target_time, job.days_in_advance, after=now)

        if job.next_run_at is None:
            # Bestandsdaten: einplanen, aber nicht rückwirkend ausführen
            advance()
            db.commit()
            log.info("Job %s: next_run_at initialisiert auf %s", job.id, job.next_run_at)
            return

        scheduled_at = _as_utc(job.next_run_at)
        if scheduled_at > now and (upcoming is None or upcoming.scheduled_at != scheduled_at):
            return  # von einem anderen Lauf weitergeschaltet oder vom Nutzer verschoben

        user = db.query(User).filter(User.id == job.user_id).first()
        if user is None:
            log.error("Job %s: user %s not found", job.id, job.user_id)
            return
        if not user.active:
            log.info("Job %s: Nutzer ist inaktiv", job.id)
            return

        # Im Vorlauf liegt now vor dem geplanten Lauf. Ohne max() würde advance()
        # denselben Termin erneut einplanen.
        now = max(now, scheduled_at)

        # target_date leitet sich vom geplanten Lauf ab — bei Nachholläufen
        # bleibt so das ursprünglich gemeinte Kursdatum erhalten
        target_date = class_date_for_run(scheduled_at, job.days_in_advance)
        log.info("Job %s: due for %s (geplant %s)", job.id, target_date, scheduled_at)

        class_start = datetime.combine(target_date, job.target_time, tzinfo=BERLIN)
        if class_start <= now:
            log.warning("Job %s: Lauf verpasst, Kurs am %s liegt in der Vergangenheit", job.id, target_date)
            db.add(BookingLog(
                job_id=job.id,
                target_date=target_date,
                status=BookingStatus.FAILED,
                message="Lauf verpasst: Der Worker war zum geplanten Zeitpunkt nicht aktiv und der Termin liegt bereits in der Vergangenheit.",
            ))
            advance()
            db.commit()
            return

        if already_booked(db, job, target_date):
            log.info("Job %s: already booked for %s, skipping", job.id, target_date)
            advance()
            db.commit()
            return

        try:
            password = decrypt(user.encrypted_password, aad=user.eversports_user_id)
            booking_args = _booking_args(job, user, password, target_date)
            if upcoming is not None:
                result = _book_upcoming(job, booking_args, upcoming, clock)
            else:
                result = book_session(**booking_args)
            log_entry = BookingLog(
                job_id=job.id,
                target_date=target_date,
                status=result["status"],
                message=result.get("order_id"),
            )
            log.info("Job %s: %s order=%s event_type=%s", job.id, result["status"], result.get("order_id"), result.get("event_type"))
            if result["status"] == BookingStatus.SUCCESS and result.get("event_type") and job.event_type != result["event_type"]:
                job.event_type = result["event_type"]
                db.add(job)
            if result["status"] == BookingStatus.WAITLIST:
                try:
                    send_waitlist_notification(user.email, job, target_date)
                except Exception as email_exc:
                    log.error("Job %s: could not send waitlist notification — %s", job.id, email_exc)
        except Exception as exc:
            log_entry = BookingLog(
                job_id=job.id,
                target_date=target_date,
                status=BookingStatus.FAILED,
                message=str(exc),
            )
            log.error("Job %s: failed — %s", job.id, exc)
            try:
                send_booking_failure_email(user.email, job, str(exc), target_date)
            except Exception as email_exc:
                log.error("Job %s: could not send failure email — %s", job.id, email_exc)
            if admin_emails:
                try:
                    send_admin_booking_failure_email(admin_emails, user.email, job, str(exc), target_date)
                except Exception as email_exc:
                    log.error("Job %s: could not send admin failure email — %s", job.id, email_exc)

        if job.debug and log_entry.status == BookingStatus.SUCCESS:
            try:
                cancel_booking(
                    email=user.email,
                    password=password,
                    class_name=job.class_name,
                    facility_id=job.facility_id,
                )
                log_entry.message = f"[DEBUG] booked and cancelled"
                log.info("Job %s: debug booking cancelled", job.id)
            except Exception as cancel_exc:
                log_entry.message = f"[DEBUG] booked but cancel failed: {cancel_exc}"
                log.error("Job %s: debug cancel failed — %s", job.id, cancel_exc)
                try:
                    send_debug_cancel_failure_email(user.email, job, str(cancel_exc), target_date)
                except Exception as email_exc:
                    log.error("Job %s: could not send debug cancel failure email — %s", job.id, email_exc)

        db.add(log_entry)
        if log_entry.status in ("success", "already_booked", "waitlist"):
            user.total_bookings_executed += 1
        advance()
        db.commit()

        if job.one_time and log_entry.status in ("success", "already_booked"):
            log.info("Job %s: one-time job executed successfully, deleting", job.id)
            db.delete(job)
            db.commit()
    finally:
        db.close()


def run(now: datetime, session_factory=None, clock: Clock | None = None) -> None:
    if session_factory is None:
        session_factory = SessionLocal

    clock = clock or Clock()
    now = _normalize_now(now)
    now_utc = now.astimezone(timezone.utc)
    db = session_factory()
    try:
        try:
            record_start(db, now_utc)
        except Exception as exc:
            db.rollback()
            log.error("Heartbeat (Start) konnte nicht geschrieben werden: %s", exc)
        due_jobs = (
            db.query(BookingJob.id, BookingJob.next_run_at)
            .join(User, BookingJob.user_id == User.id)
            .filter(
                BookingJob.enabled.is_(True),
                User.active.is_(True),
                or_(BookingJob.next_run_at.is_(None), BookingJob.next_run_at <= now_utc + LOOKAHEAD),
            )
            .all()
        )
        # Anstehende Jobs zuerst: nur bei ihnen zählt jede Sekunde
        due_jobs.sort(key=lambda row: row.next_run_at is None or _as_utc(row.next_run_at) <= now_utc)
        due_job_ids = [row.id for row in due_jobs]
        admin_emails = [
            u.email for u in db.query(User).filter(User.role == "admin", User.active.is_(True)).all()
        ]
        log.info("Found %d due jobs, %d admins", len(due_job_ids), len(admin_emails))
    finally:
        db.close()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(process_job, jid, now, session_factory, admin_emails, clock): jid for jid in due_job_ids}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                log.error("Job %s: unhandled thread error — %s", futures[future], exc)

    _run_push_notifications(now, session_factory)

    db = session_factory()
    try:
        # Ende in Echtzeit (nicht `now`): ein Lauf wartet ggf. auf die Öffnung
        record_finish(db, max(now_utc, clock.now()), len(due_job_ids))
    except Exception as exc:
        log.error("Heartbeat (Ende) konnte nicht geschrieben werden: %s", exc)
    finally:
        db.close()


def _run_push_notifications(now: datetime, session_factory) -> None:
    db = session_factory()
    try:
        users_with_subs = (
            db.query(User)
            .join(PushSubscription, PushSubscription.user_id == User.id)
            .filter(User.active.is_(True))
            .distinct()
            .all()
        )
        log.info("Push notifications: checking %d users with subscriptions", len(users_with_subs))
        for user in users_with_subs:
            try:
                password = decrypt(user.encrypted_password, aad=user.eversports_user_id)
                bookings = fetch_upcoming_bookings(user.email, password)
                send_push_notifications(db, user, bookings, now)
            except Exception as exc:
                log.error("Push notification error for user %s: %s", user.email, exc)
    finally:
        db.close()


def main() -> None:
    configure_pool(MAX_WORKERS)
    run(datetime.now(BERLIN))


if __name__ == "__main__":
    main()
