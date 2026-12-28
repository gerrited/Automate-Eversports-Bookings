import os
import threading
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from backend.models.booking_job import BookingJob
from backend.models.booking_log import BookingLog
from backend.models.user import User
from worker.worker import MAX_WORKERS, already_booked, process_job, run
from worker.email import send_admin_booking_failure_email

BERLIN = ZoneInfo("Europe/Berlin")


def _utc(naive_berlin: datetime) -> datetime:
    """Naive Berlin-Zeit → UTC-aware (so wie next_run_at gespeichert wird)."""
    return naive_berlin.replace(tzinfo=BERLIN).astimezone(timezone.utc)


def _user(db, uid="u1", ev="ev1", email="a@b.com", active=True):
    u = User(id=uid, eversports_user_id=ev, email=email, encrypted_password="enc", active=active)
    db.add(u)
    db.commit()
    return u


# Standard-Lauf in den Tests: Freitag 2026-04-10 18:00 Berlin (+4 Tage = Dienstag 14.04.)
DEFAULT_NEXT_RUN = datetime(2026, 4, 10, 18, 0)


def _job(db, jid="j1", uid="u1", weekday=1, days=4, one_time=False, next_run=DEFAULT_NEXT_RUN):
    j = BookingJob(
        id=jid, user_id=uid, weekday=weekday,
        target_time=time(18, 0), facility_id="73041",
        class_name="CrossFit", days_in_advance=days, enabled=True,
        one_time=one_time,
        next_run_at=_utc(next_run) if next_run else None,
    )
    db.add(j)
    db.commit()
    return j


# --- already_booked ---

def test_already_booked_true_when_success_log_exists(db_session):
    _user(db_session)
    job = _job(db_session)
    db_session.add(BookingLog(
        job_id="j1", target_date=date(2026, 4, 14), status="success", message="ord-1"
    ))
    db_session.commit()
    assert already_booked(db_session, job, date(2026, 4, 14)) is True


def test_already_booked_false_when_no_log(db_session):
    _user(db_session)
    job = _job(db_session)
    assert already_booked(db_session, job, date(2026, 4, 14)) is False


def test_already_booked_false_when_only_failed_log(db_session):
    _user(db_session)
    job = _job(db_session)
    db_session.add(BookingLog(
        job_id="j1", target_date=date(2026, 4, 14), status="failed", message="err"
    ))
    db_session.commit()
    assert already_booked(db_session, job, date(2026, 4, 14)) is False


def test_already_booked_true_when_waitlist_log_exists(db_session):
    _user(db_session)
    job = _job(db_session)
    db_session.add(BookingLog(
        job_id="j1", target_date=date(2026, 4, 14), status="waitlist", message=None
    ))
    db_session.commit()
    assert already_booked(db_session, job, date(2026, 4, 14)) is True


# --- process_job ---

def test_process_job_books_and_writes_success_log(db_session, session_factory, mocker):
    _user(db_session, uid="pj1", ev="ev_pj1", email="pj1@b.com")
    _job(db_session, jid="jpj1", uid="pj1", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="plainpass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-pj1"})

    process_job("jpj1", friday_18, session_factory, [])

    log = db_session.query(BookingLog).filter(BookingLog.job_id == "jpj1").first()
    assert log is not None
    assert log.status == "success"
    assert log.message == "ord-pj1"
    assert log.target_date == date(2026, 4, 14)


def test_process_job_skips_already_booked(db_session, session_factory, mocker):
    _user(db_session, uid="pj2", ev="ev_pj2", email="pj2@b.com")
    _job(db_session, jid="jpj2", uid="pj2", weekday=1, days=4)
    db_session.add(BookingLog(
        job_id="jpj2", target_date=date(2026, 4, 14), status="success", message="old"
    ))
    db_session.commit()

    mock_book = mocker.patch("worker.worker.book_session")
    process_job("jpj2", datetime(2026, 4, 10, 18, 0), session_factory, [])
    mock_book.assert_not_called()


def test_process_job_logs_failure_and_sends_email(db_session, session_factory, mocker):
    _user(db_session, uid="pj3", ev="ev_pj3", email="pj3@b.com")
    _job(db_session, jid="jpj3", uid="pj3", weekday=1, days=4)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mock_email = mocker.patch("worker.worker.send_booking_failure_email")

    process_job("jpj3", datetime(2026, 4, 10, 18, 0), session_factory, [])

    log = db_session.query(BookingLog).filter(BookingLog.job_id == "jpj3").first()
    assert log.status == "failed"
    assert "Class full" in log.message
    mock_email.assert_called_once()


def test_process_job_deletes_one_time_job_after_success(db_session, session_factory, mocker):
    _user(db_session, uid="pj4", ev="ev_pj4", email="pj4@b.com")
    _job(db_session, jid="jpj4", uid="pj4", weekday=1, days=4, one_time=True)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-pj4"})

    process_job("jpj4", datetime(2026, 4, 10, 18, 0), session_factory, [])

    remaining = db_session.query(BookingJob).filter(BookingJob.id == "jpj4").first()
    assert remaining is None


# --- MAX_WORKERS ---

def test_max_workers_is_30():
    assert MAX_WORKERS == 30


# --- run (parallel) ---

def test_run_books_due_job_and_writes_success_log(db_session, session_factory, mocker):
    _user(db_session, uid="u2", ev="ev2", email="b@b.com")
    _job(db_session, jid="j2", uid="u2", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)  # Friday 18:00 + 4 days = Tuesday

    mocker.patch("worker.worker.decrypt", return_value="plainpass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-42"})

    run(friday_18, session_factory)

    log = db_session.query(BookingLog).filter(BookingLog.job_id == "j2").first()
    assert log is not None
    assert log.status == "success"
    assert log.message == "ord-42"
    assert log.target_date == date(2026, 4, 14)


def test_run_skips_job_with_future_next_run_at(db_session, session_factory, mocker):
    _user(db_session, uid="u3", ev="ev3", email="c@b.com")
    # Lauf erst um 19:00 — um 18:00 noch nicht fällig
    _job(db_session, jid="j3", uid="u3", next_run=datetime(2026, 4, 10, 19, 0))

    mock_book = mocker.patch("worker.worker.book_session")
    run(datetime(2026, 4, 10, 18, 0), session_factory)
    mock_book.assert_not_called()


def test_run_skips_already_booked(db_session, session_factory, mocker):
    _user(db_session, uid="u4", ev="ev4", email="d@b.com")
    _job(db_session, jid="j4", uid="u4", weekday=1, days=4)
    db_session.add(BookingLog(
        job_id="j4", target_date=date(2026, 4, 14), status="success", message="old"
    ))
    db_session.commit()

    mock_book = mocker.patch("worker.worker.book_session")
    run(datetime(2026, 4, 10, 18, 0), session_factory)
    mock_book.assert_not_called()


def test_run_logs_failure_and_continues(db_session, session_factory, mocker):
    _user(db_session, uid="u5", ev="ev5", email="e@b.com")
    _user(db_session, uid="u6", ev="ev6", email="f@b.com")
    _job(db_session, jid="j5", uid="u5", weekday=1, days=4)
    _job(db_session, jid="j6", uid="u6", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    # Use email to determine outcome deterministically across threads
    def book_by_email(**kwargs):
        if kwargs["email"] == "e@b.com":
            raise RuntimeError("Class full")
        return {"status": "success", "order_id": "ord-99"}
    mocker.patch("worker.worker.book_session", side_effect=book_by_email)
    mocker.patch("worker.worker.send_booking_failure_email")

    run(friday_18, session_factory)

    log5 = db_session.query(BookingLog).filter(BookingLog.job_id == "j5").first()
    log6 = db_session.query(BookingLog).filter(BookingLog.job_id == "j6").first()
    assert log5.status == "failed"
    assert "Class full" in log5.message
    assert log6.status == "success"


def test_run_skips_disabled_job(db_session, session_factory, mocker):
    _user(db_session, uid="u7", ev="ev7", email="g@b.com")
    j = BookingJob(
        id="j7", user_id="u7", weekday=1,
        target_time=time(18, 0), facility_id="73041",
        class_name="CrossFit", days_in_advance=4, enabled=False,
    )
    db_session.add(j)
    db_session.commit()

    mock_book = mocker.patch("worker.worker.book_session")
    run(datetime(2026, 4, 10, 18, 0), session_factory)
    mock_book.assert_not_called()


def test_run_skips_inactive_user_job(db_session, session_factory, mocker):
    _user(db_session, uid="u8", ev="ev8", email="h@b.com", active=False)
    _job(db_session, jid="j8", uid="u8", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="plainpass")
    mock_book = mocker.patch("worker.worker.book_session")
    run(friday_18, session_factory)
    mock_book.assert_not_called()


# --- email notifications ---

def test_run_sends_failure_email_on_booking_error(db_session, session_factory, mocker):
    _user(db_session, uid="u9", ev="ev9", email="i@b.com")
    _job(db_session, jid="j9", uid="u9", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mock_email = mocker.patch("worker.worker.send_booking_failure_email")

    run(friday_18, session_factory)

    mock_email.assert_called_once()
    call_args = mock_email.call_args
    assert call_args[0][0] == "i@b.com"
    assert "Class full" in call_args[0][2]


def test_run_does_not_send_email_on_success(db_session, session_factory, mocker):
    _user(db_session, uid="u10", ev="ev10", email="j@b.com")
    _job(db_session, jid="j10", uid="u10", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-1"})
    mock_email = mocker.patch("worker.worker.send_booking_failure_email")

    run(friday_18, session_factory)

    mock_email.assert_not_called()


def test_run_does_not_send_email_on_already_booked(db_session, session_factory, mocker):
    _user(db_session, uid="u11", ev="ev11", email="k@b.com")
    _job(db_session, jid="j11", uid="u11", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "already_booked"})
    mock_email = mocker.patch("worker.worker.send_booking_failure_email")

    run(friday_18, session_factory)

    mock_email.assert_not_called()


def test_run_continues_when_email_sending_fails(db_session, session_factory, mocker):
    _user(db_session, uid="u12", ev="ev12", email="l@b.com")
    _user(db_session, uid="u13", ev="ev13", email="m@b.com")
    _job(db_session, jid="j12", uid="u12", weekday=1, days=4)
    _job(db_session, jid="j13", uid="u13", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    def book_by_email(**kwargs):
        if kwargs["email"] == "l@b.com":
            raise RuntimeError("Class full")
        return {"status": "success", "order_id": "ord-99"}
    mocker.patch("worker.worker.book_session", side_effect=book_by_email)
    mocker.patch("worker.worker.send_booking_failure_email", side_effect=Exception("Resend down"))

    run(friday_18, session_factory)

    log12 = db_session.query(BookingLog).filter(BookingLog.job_id == "j12").first()
    log13 = db_session.query(BookingLog).filter(BookingLog.job_id == "j13").first()
    assert log12.status == "failed"
    assert log13.status == "success"


def test_run_deletes_one_time_job_after_success(db_session, session_factory, mocker):
    _user(db_session, uid="ot1", ev="ev_ot1", email="ot1@b.com")
    _job(db_session, jid="jot1", uid="ot1", weekday=1, days=4, one_time=True)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-ot1"})

    run(friday_18, session_factory)

    remaining = db_session.query(BookingJob).filter(BookingJob.id == "jot1").first()
    assert remaining is None


def test_run_deletes_one_time_job_after_already_booked(db_session, session_factory, mocker):
    _user(db_session, uid="ot2", ev="ev_ot2", email="ot2@b.com")
    _job(db_session, jid="jot2", uid="ot2", weekday=1, days=4, one_time=True)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "already_booked", "order_id": None})

    run(friday_18, session_factory)

    remaining = db_session.query(BookingJob).filter(BookingJob.id == "jot2").first()
    assert remaining is None


def test_run_keeps_one_time_job_after_failure(db_session, session_factory, mocker):
    _user(db_session, uid="ot3", ev="ev_ot3", email="ot3@b.com")
    _job(db_session, jid="jot3", uid="ot3", weekday=1, days=4, one_time=True)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mocker.patch("worker.worker.send_booking_failure_email")

    run(friday_18, session_factory)

    remaining = db_session.query(BookingJob).filter(BookingJob.id == "jot3").first()
    assert remaining is not None


def test_run_keeps_regular_job_after_success(db_session, session_factory, mocker):
    _user(db_session, uid="ot4", ev="ev_ot4", email="ot4@b.com")
    _job(db_session, jid="jot4", uid="ot4", weekday=1, days=4, one_time=False)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-ot4"})

    run(friday_18, session_factory)

    remaining = db_session.query(BookingJob).filter(BookingJob.id == "jot4").first()
    assert remaining is not None


# --- next_run_at-Scheduling ---

def test_run_initialisiert_null_next_run_at_ohne_zu_buchen(db_session, session_factory, mocker):
    # Bestandsdaten: next_run_at ist NULL → Worker plant den Job ein, bucht aber nicht
    _user(db_session, uid="nr1", ev="ev_nr1", email="nr1@b.com")
    _job(db_session, jid="jnr1", uid="nr1", next_run=None)

    mock_book = mocker.patch("worker.worker.book_session")
    now = datetime(2026, 4, 10, 18, 0)
    run(now, session_factory)

    mock_book.assert_not_called()
    db_session.expire_all()
    job = db_session.query(BookingJob).filter(BookingJob.id == "jnr1").first()
    assert job.next_run_at is not None
    # Nächster Lauf: Freitag 17.04. 18:00 Berlin (Kurs Di, 4 Tage Vorlauf), strikt nach now
    assert job.next_run_at.replace(tzinfo=timezone.utc) == _utc(datetime(2026, 4, 17, 18, 0))


def test_process_job_schaltet_next_run_at_nach_erfolg_weiter(db_session, session_factory, mocker):
    _user(db_session, uid="nr2", ev="ev_nr2", email="nr2@b.com")
    _job(db_session, jid="jnr2", uid="nr2")

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord"})

    process_job("jnr2", datetime(2026, 4, 10, 18, 0), session_factory, [])

    db_session.expire_all()
    job = db_session.query(BookingJob).filter(BookingJob.id == "jnr2").first()
    assert job.next_run_at.replace(tzinfo=timezone.utc) == _utc(datetime(2026, 4, 17, 18, 0))


def test_next_run_at_wird_auch_nach_fehler_weitergeschaltet(db_session, session_factory, mocker):
    # Ein Slot wird genau einmal versucht — wie bisher beim 15-Minuten-Fenster
    _user(db_session, uid="nr3", ev="ev_nr3", email="nr3@b.com")
    _job(db_session, jid="jnr3", uid="nr3")

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mocker.patch("worker.worker.send_booking_failure_email")

    process_job("jnr3", datetime(2026, 4, 10, 18, 0), session_factory, [])

    db_session.expire_all()
    job = db_session.query(BookingJob).filter(BookingJob.id == "jnr3").first()
    assert job.next_run_at.replace(tzinfo=timezone.utc) == _utc(datetime(2026, 4, 17, 18, 0))


def test_verspaeteter_lauf_wird_nachgeholt(db_session, session_factory, mocker):
    # Worker war beim geplanten Lauf (Fr 18:00) down; Sa 09:00 wird nachgeholt,
    # denn der Kurs (Di 14.04. 18:00) liegt noch in der Zukunft
    _user(db_session, uid="nr4", ev="ev_nr4", email="nr4@b.com")
    _job(db_session, jid="jnr4", uid="nr4", next_run=datetime(2026, 4, 10, 18, 0))

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mock_book = mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord"})

    run(datetime(2026, 4, 11, 9, 0), session_factory)

    mock_book.assert_called_once()
    log = db_session.query(BookingLog).filter(BookingLog.job_id == "jnr4").first()
    # target_date leitet sich vom geplanten Lauf ab, nicht von now
    assert log.target_date == date(2026, 4, 14)
    db_session.expire_all()
    job = db_session.query(BookingJob).filter(BookingJob.id == "jnr4").first()
    assert job.next_run_at.replace(tzinfo=timezone.utc) == _utc(datetime(2026, 4, 17, 18, 0))


def test_zu_spaeter_lauf_wird_uebersprungen_und_geloggt(db_session, session_factory, mocker):
    # Worker war so lange down, dass der Kurs (Di 14.04. 18:00) schon vorbei ist
    _user(db_session, uid="nr5", ev="ev_nr5", email="nr5@b.com")
    _job(db_session, jid="jnr5", uid="nr5", next_run=datetime(2026, 4, 10, 18, 0))

    mock_book = mocker.patch("worker.worker.book_session")

    run(datetime(2026, 4, 15, 10, 0), session_factory)

    mock_book.assert_not_called()
    log = db_session.query(BookingLog).filter(BookingLog.job_id == "jnr5").first()
    assert log is not None
    assert log.status == "failed"
    assert "verpasst" in log.message.lower()
    assert log.target_date == date(2026, 4, 14)
    db_session.expire_all()
    job = db_session.query(BookingJob).filter(BookingJob.id == "jnr5").first()
    # Nächster Lauf: Freitag 17.04. 18:00
    assert job.next_run_at.replace(tzinfo=timezone.utc) == _utc(datetime(2026, 4, 17, 18, 0))


def test_process_job_ueberspringt_wenn_next_run_at_in_zukunft(db_session, session_factory, mocker):
    # Schutz gegen Doppelausführung: ein anderer Worker hat den Job schon weitergeschaltet
    _user(db_session, uid="nr6", ev="ev_nr6", email="nr6@b.com")
    _job(db_session, jid="jnr6", uid="nr6", next_run=datetime(2026, 4, 17, 18, 0))

    mock_book = mocker.patch("worker.worker.book_session")
    process_job("jnr6", datetime(2026, 4, 10, 18, 0), session_factory, [])
    mock_book.assert_not_called()
    # und es darf auch kein Log geschrieben werden
    assert db_session.query(BookingLog).filter(BookingLog.job_id == "jnr6").first() is None


# --- admin failure notifications ---

def _admin(db, uid="a1", ev="ev_a1", email="admin@b.com"):
    u = User(id=uid, eversports_user_id=ev, email=email, encrypted_password="enc", active=True, role="admin")
    db.add(u)
    db.commit()
    return u


def test_run_sends_admin_failure_email_when_booking_fails(db_session, session_factory, mocker):
    _admin(db_session, uid="adm1", ev="ev_adm1", email="admin@b.com")
    _user(db_session, uid="usr1", ev="ev_usr1", email="user@b.com")
    _job(db_session, jid="jadm1", uid="usr1", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mocker.patch("worker.worker.send_booking_failure_email")
    mock_admin_email = mocker.patch("worker.worker.send_admin_booking_failure_email")

    run(friday_18, session_factory)

    mock_admin_email.assert_called_once()
    args = mock_admin_email.call_args[0]
    assert args[0] == ["admin@b.com"]
    assert args[1] == "user@b.com"
    assert "Class full" in args[3]


def test_run_does_not_send_admin_failure_email_on_success(db_session, session_factory, mocker):
    _admin(db_session, uid="adm2", ev="ev_adm2", email="admin2@b.com")
    _user(db_session, uid="usr2", ev="ev_usr2", email="user2@b.com")
    _job(db_session, jid="jadm2", uid="usr2", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord-1"})
    mock_admin_email = mocker.patch("worker.worker.send_admin_booking_failure_email")

    run(friday_18, session_factory)

    mock_admin_email.assert_not_called()


def test_run_does_not_send_admin_failure_email_when_no_admins(db_session, session_factory, mocker):
    _user(db_session, uid="usr3", ev="ev_usr3", email="user3@b.com")
    _job(db_session, jid="jadm3", uid="usr3", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mocker.patch("worker.worker.send_booking_failure_email")
    mock_admin_email = mocker.patch("worker.worker.send_admin_booking_failure_email")

    run(friday_18, session_factory)

    mock_admin_email.assert_not_called()


def test_run_sends_admin_email_to_all_active_admins(db_session, session_factory, mocker):
    _admin(db_session, uid="adm3a", ev="ev_adm3a", email="admin3a@b.com")
    _admin(db_session, uid="adm3b", ev="ev_adm3b", email="admin3b@b.com")
    _user(db_session, uid="usr4", ev="ev_usr4", email="user4@b.com")
    _job(db_session, jid="jadm4", uid="usr4", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Class full"))
    mocker.patch("worker.worker.send_booking_failure_email")
    mock_admin_email = mocker.patch("worker.worker.send_admin_booking_failure_email")

    run(friday_18, session_factory)

    mock_admin_email.assert_called_once()
    admin_emails_arg = mock_admin_email.call_args[0][0]
    assert set(admin_emails_arg) == {"admin3a@b.com", "admin3b@b.com"}


def test_process_job_logs_waitlist_status(db_session, session_factory, mocker):
    _user(db_session, uid="wl1", ev="ev_wl1", email="wl1@b.com")
    _job(db_session, jid="jwl1", uid="wl1", weekday=1, days=4)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "waitlist", "order_id": None, "event_type": "class"})
    mock_waitlist_email = mocker.patch("worker.worker.send_waitlist_notification")
    mock_failure_email = mocker.patch("worker.worker.send_booking_failure_email")

    process_job("jwl1", datetime(2026, 4, 10, 18, 0), session_factory, [])

    log_entry = db_session.query(BookingLog).filter(BookingLog.job_id == "jwl1").first()
    assert log_entry.status == "waitlist"
    mock_waitlist_email.assert_called_once()
    mock_failure_email.assert_not_called()


def test_run_sends_waitlist_email_on_waitlist_status(db_session, session_factory, mocker):
    _user(db_session, uid="wl2", ev="ev_wl2", email="wl2@b.com")
    _job(db_session, jid="jwl2", uid="wl2", weekday=1, days=4)
    friday_18 = datetime(2026, 4, 10, 18, 0)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "waitlist", "order_id": None, "event_type": "class"})
    mock_waitlist_email = mocker.patch("worker.worker.send_waitlist_notification")

    run(friday_18, session_factory)

    mock_waitlist_email.assert_called_once()
    log_entry = db_session.query(BookingLog).filter(BookingLog.job_id == "jwl2").first()
    assert log_entry.status == "waitlist"


def test_one_time_job_not_deleted_on_waitlist(db_session, session_factory, mocker):
    _user(db_session, uid="wl3", ev="ev_wl3", email="wl3@b.com")
    _job(db_session, jid="jwl3", uid="wl3", weekday=1, days=4, one_time=True)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "waitlist", "order_id": None, "event_type": "class"})
    mocker.patch("worker.worker.send_waitlist_notification")

    process_job("jwl3", datetime(2026, 4, 10, 18, 0), session_factory, [])

    remaining = db_session.query(BookingJob).filter(BookingJob.id == "jwl3").first()
    assert remaining is not None


def test_process_job_increments_counter_on_success(db_session, session_factory, mocker):
    user = _user(db_session, uid="cnt1", ev="ev_cnt1", email="cnt1@b.com")
    _job(db_session, jid="jcnt1", uid="cnt1", weekday=1, days=4)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "success", "order_id": "ord"})

    process_job("jcnt1", datetime(2026, 4, 10, 18, 0), session_factory, [])

    db_session.refresh(user)
    assert user.total_bookings_executed == 1


def test_process_job_increments_counter_on_already_booked(db_session, session_factory, mocker):
    user = _user(db_session, uid="cnt2", ev="ev_cnt2", email="cnt2@b.com")
    _job(db_session, jid="jcnt2", uid="cnt2", weekday=1, days=4)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "already_booked"})

    process_job("jcnt2", datetime(2026, 4, 10, 18, 0), session_factory, [])

    db_session.refresh(user)
    assert user.total_bookings_executed == 1


def test_process_job_increments_counter_on_waitlist(db_session, session_factory, mocker):
    user = _user(db_session, uid="cnt3", ev="ev_cnt3", email="cnt3@b.com")
    _job(db_session, jid="jcnt3", uid="cnt3", weekday=1, days=4)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", return_value={"status": "waitlist"})
    mocker.patch("worker.worker.send_waitlist_notification")

    process_job("jcnt3", datetime(2026, 4, 10, 18, 0), session_factory, [])

    db_session.refresh(user)
    assert user.total_bookings_executed == 1


def test_process_job_does_not_increment_counter_on_failure(db_session, session_factory, mocker):
    user = _user(db_session, uid="cnt4", ev="ev_cnt4", email="cnt4@b.com")
    _job(db_session, jid="jcnt4", uid="cnt4", weekday=1, days=4)

    mocker.patch("worker.worker.decrypt", return_value="pass")
    mocker.patch("worker.worker.book_session", side_effect=RuntimeError("Fehler"))
    mocker.patch("worker.worker.send_booking_failure_email")

    process_job("jcnt4", datetime(2026, 4, 10, 18, 0), session_factory, [])

    db_session.refresh(user)
    assert user.total_bookings_executed == 0


from unittest.mock import patch
from backend.models.push_subscription import PushSubscription


def test_run_calls_push_notifications_for_subscribed_users(db_session, session_factory):
    from backend.core.encryption import encrypt
    u = User(
        id="u-push",
        eversports_user_id="ev-push",
        email="push@example.com",
        encrypted_password=encrypt("secret", aad="ev-push"),
        active=True,
        notification_advance_minutes=60,
    )
    db_session.add(u)
    sub = PushSubscription(user_id="u-push", endpoint="https://push.example.com/x", p256dh="k", auth="a")
    db_session.add(sub)
    db_session.commit()

    now = datetime(2026, 5, 6, 9, 0)

    with patch("worker.worker.fetch_upcoming_bookings", return_value=[]) as mock_fetch, \
         patch("worker.worker.send_push_notifications") as mock_notify:
        run(now, session_factory)
        mock_fetch.assert_called_once_with("push@example.com", "secret")
        mock_notify.assert_called_once()


# --- Vorlauf: vorbereiten, warten, pünktlich buchen ---

import pytest
import requests
from datetime import timedelta
from types import SimpleNamespace

from backend.eversports import BookingRejected, PreparedBooking, SlotNotFound
from tests.worker.conftest import FakeClock

T = _utc(DEFAULT_NEXT_RUN)
LEAD_START = datetime(2026, 4, 10, 17, 59)


@pytest.fixture
def lead(db_session, session_factory, mocker):
    """Worker startet um 17:59; der Job öffnet um 18:00. Eversports ist gemockt."""
    _user(db_session)
    clock = FakeClock(_utc(LEAD_START))
    calls, prepare_times, booked = [], [], []
    prepared = PreparedBooking(
        session=requests.Session(), facility_id="73041", target_date=date(2026, 4, 14),
        target_time="18:00", class_name="CrossFit", event_type="class", bookable_item_id="u1",
    )

    def fake_prepare(**kwargs):
        prepare_times.append(clock.now())
        return prepared

    def fake_book(_prepared):
        calls.append(clock.now())
        booked.append(_prepared.bookable_item_id)
        return {"status": "success", "order_id": "ord", "event_type": "class"}

    mocker.patch("worker.worker.decrypt", return_value="pass")
    ns = SimpleNamespace(
        clock=clock, calls=calls, prepare_times=prepare_times, prepared=prepared, booked=booked,
        fake_prepare=fake_prepare, session_factory=session_factory,
        prepare=mocker.patch("worker.worker.prepare_booking", side_effect=fake_prepare),
        find_slot=mocker.patch("worker.worker.find_slot"),
        book=mocker.patch("worker.punctual.book_prepared", side_effect=fake_book),
        book_session=mocker.patch("worker.worker.book_session"),
        send_failure=mocker.patch("worker.worker.send_booking_failure_email"),
    )
    ns.run = lambda now=LEAD_START: run(now, session_factory, clock)
    return ns


def _change_on_first_find_slot(lead, change):
    """Simuliert eine Änderung durch den Nutzer, während der Worker wartet."""
    def side_effect(*args, **kwargs):
        if lead.find_slot.call_count == 1:
            db = lead.session_factory()
            change(db)
            db.commit()
            db.close()
    lead.find_slot.side_effect = side_effect


def test_vorlauf_bucht_puenktlich_und_genau_einmal(db_session, lead):
    _job(db_session)
    lead.run()
    lead.run(datetime(2026, 4, 10, 18, 14))

    assert lead.calls == [T]
    lead.book_session.assert_not_called()
    log = db_session.query(BookingLog).one()
    assert log.target_date == date(2026, 4, 14)
    db_session.expire_all()
    next_run_at = db_session.query(BookingJob).one().next_run_at
    assert next_run_at.replace(tzinfo=timezone.utc) == _utc(datetime(2026, 4, 17, 18, 0))


def test_job_jenseits_des_vorlaufs_bleibt_liegen(db_session, lead):
    _job(db_session, next_run=LEAD_START + timedelta(seconds=91))
    lead.run()
    lead.prepare.assert_not_called()
    lead.book.assert_not_called()


@pytest.mark.parametrize("change", ["deleted", "disabled", "moved", "user_inactive"])
def test_aenderung_waehrend_des_wartens_verhindert_buchung(db_session, lead, change):
    _job(db_session)

    def apply(db):
        job = db.query(BookingJob).one()
        if change == "deleted":
            db.delete(job)
        elif change == "disabled":
            job.enabled = False
        elif change == "moved":
            job.next_run_at = _utc(datetime(2026, 4, 11, 18, 0))
        else:
            db.query(User).one().active = False

    _change_on_first_find_slot(lead, apply)
    lead.run()

    lead.prepare.assert_called_once()
    lead.book.assert_not_called()
    lead.book_session.assert_not_called()
    assert db_session.query(BookingLog).count() == 0


def test_geaenderter_kurs_wird_neu_vorbereitet(db_session, lead):
    _job(db_session)

    def apply(db):
        db.query(BookingJob).one().class_name = "Yoga"

    _change_on_first_find_slot(lead, apply)
    lead.run()

    assert lead.prepare.call_count == 2
    assert lead.prepare.call_args.kwargs["class_name"] == "Yoga"
    assert lead.calls == [T]


def test_fehlgeschlagene_vorbereitung_wird_ab_t_wiederholt(db_session, lead):
    _job(db_session)

    def flaky(**kwargs):
        result = lead.fake_prepare(**kwargs)
        if len(lead.prepare_times) == 1:
            raise requests.Timeout()
        return result

    lead.prepare.side_effect = flaky
    lead.run()

    assert lead.prepare_times[1] == T
    assert db_session.query(BookingLog).one().status == "success"


def test_langsamer_login_bucht_sofort(db_session, lead):
    _job(db_session)

    def slow(**kwargs):
        lead.clock.sleep(63)
        return lead.prepared

    lead.prepare.side_effect = slow
    lead.run()
    assert lead.calls == [T + timedelta(seconds=3)]


def test_refresh_fehler_verhindert_buchung_nicht(db_session, lead):
    _job(db_session)
    lead.find_slot.side_effect = [None, requests.Timeout()]
    lead.run()
    assert lead.find_slot.call_args.kwargs["timeout"] == 3
    assert lead.calls == [T]


def test_haengender_refresh_verzoegert_buchung_nicht(db_session, lead):
    _job(db_session)
    release = threading.Event()

    def slow_refresh(prepared, **kwargs):
        if lead.find_slot.call_count == 2:
            release.wait(5)
            prepared.bookable_item_id = "zu-spaet"

    lead.find_slot.side_effect = slow_refresh
    original_wait = lead.clock.wait_for

    def wait_for(event, seconds):
        lead.clock.hang = True
        return original_wait(event, seconds)

    lead.clock.wait_for = wait_for
    try:
        lead.run()
    finally:
        release.set()
    assert lead.calls == [T]
    assert lead.booked == ["u1"]


def test_refresh_uebernimmt_neue_slot_id(db_session, lead):
    _job(db_session)

    def refresh(prepared, **kwargs):
        if lead.find_slot.call_count == 2:
            prepared.bookable_item_id = "u2"

    lead.find_slot.side_effect = refresh
    lead.run()
    assert lead.booked == ["u2"]


def test_refresh_ohne_slot_erzwingt_neue_suche(db_session, lead):
    _job(db_session)

    def refresh(prepared, **kwargs):
        if lead.find_slot.call_count == 2:
            prepared.bookable_item_id = None
            raise SlotNotFound("weg")

    lead.find_slot.side_effect = refresh
    lead.run()
    assert lead.booked == [None]


def test_verschobener_kurstag_bei_gleichem_lauf_wird_neu_vorbereitet(db_session, lead):
    # Di/4 Tage → Mi/5 Tage: next_run_at bleibt gleich, der Kurstag nicht
    _job(db_session)

    def apply(db):
        job = db.query(BookingJob).one()
        job.weekday, job.days_in_advance = 2, 5

    _change_on_first_find_slot(lead, apply)
    lead.run()

    assert lead.prepare.call_count == 2
    assert lead.prepare.call_args.kwargs["target_date"] == date(2026, 4, 15)
    assert db_session.query(BookingLog).one().target_date == date(2026, 4, 15)


def test_vorlauf_ohne_vorlauftage_gilt_als_verpasst(db_session, lead):
    _job(db_session, weekday=4, days=0)
    lead.run()
    lead.book.assert_not_called()
    assert "verpasst" in db_session.query(BookingLog).one().message.lower()


def test_einmaliger_job_wird_nach_puenktlicher_buchung_geloescht(db_session, lead):
    _job(db_session, one_time=True)
    lead.run()
    assert lead.calls == [T]
    assert db_session.query(BookingJob).count() == 0


def test_dauerhafte_ablehnung_ergibt_ein_log_und_eine_mail(db_session, lead):
    _job(db_session)
    lead.book.side_effect = BookingRejected("zu früh")
    lead.run()
    assert db_session.query(BookingLog).count() == 1
    lead.send_failure.assert_called_once()


# --- Parallelität ---

def test_elf_jobs_warten_gleichzeitig(db_session, session_factory, mocker):
    _user(db_session)
    for i in range(11):
        _job(db_session, jid=f"p{i}")
    barrier = threading.Barrier(11)
    passed = []

    def fake_process(job_id, *args):
        barrier.wait(timeout=5)
        passed.append(job_id)

    mocker.patch("worker.worker.process_job", side_effect=fake_process)
    run(LEAD_START, session_factory)
    assert len(passed) == 11


def test_anstehende_jobs_vor_ueberfaelligen(db_session, session_factory, mocker):
    _user(db_session)
    _job(db_session, jid="overdue", next_run=datetime(2026, 4, 10, 17, 0))
    _job(db_session, jid="upcoming")
    order = []
    mocker.patch("worker.worker.MAX_WORKERS", 1)
    mocker.patch("worker.worker.process_job", side_effect=lambda job_id, *args: order.append(job_id))
    run(LEAD_START, session_factory)
    assert order == ["upcoming", "overdue"]


def test_main_passt_db_pool_an(mocker):
    from worker.worker import main
    configure = mocker.patch("worker.worker.configure_pool")
    mocker.patch("worker.worker.run", side_effect=lambda now: configure.assert_called_once_with(30))
    main()


# --- Heartbeat ---

def test_run_schreibt_heartbeat(db_session, lead):
    from backend.models.worker_heartbeat import WorkerHeartbeat
    _job(db_session)
    lead.run()

    hb = db_session.get(WorkerHeartbeat, "worker")
    assert hb.last_started_at.replace(tzinfo=timezone.utc) == _utc(LEAD_START)
    # Ende in Echtzeit: der Lauf hat bis zur Öffnung gewartet
    assert hb.last_finished_at.replace(tzinfo=timezone.utc) == T
    assert hb.last_job_count == 1


def test_heartbeat_fehler_verhindert_buchung_nicht(db_session, lead, mocker):
    # z.B. neues Worker-Image läuft, bevor das Backend die Migration eingespielt hat
    _job(db_session)
    mocker.patch("worker.worker.record_start", side_effect=RuntimeError("no such table"))
    mocker.patch("worker.worker.record_finish", side_effect=RuntimeError("no such table"))
    lead.run()
    assert lead.calls == [T]


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="FOR UPDATE SKIP LOCKED nur auf PostgreSQL")
def test_paralleler_lauf_ueberspringt_geclaimten_job(db_session, session_factory, mocker):
    _user(db_session)
    _job(db_session)
    mocker.patch("worker.worker.decrypt", return_value="pass")
    booking = threading.Event()
    release = threading.Event()

    def blocking_book(**_kwargs):
        booking.set()
        assert release.wait(10)
        return {"status": "success", "order_id": "o"}

    book = mocker.patch("worker.worker.book_session", side_effect=blocking_book)
    a = threading.Thread(target=process_job, args=("j1", DEFAULT_NEXT_RUN, session_factory, []))
    a.start()
    try:
        assert booking.wait(10)
        process_job("j1", DEFAULT_NEXT_RUN, session_factory, [])  # zweiter Worker
        assert book.call_count == 1
    finally:
        release.set()
        a.join(10)
    assert db_session.query(BookingLog).count() == 1
