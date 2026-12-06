"""One test for each problem found in review. Each failed before its fix."""
import datetime as dt
import threading
import time

import jwt
import pytest

from app.config import DEFAULT_SECRET, Settings
from app.database import SessionLocal, utcnow
from app.errors import Conflict
from app.models import APPT_CONFIRMED, SLOT_BOOKED, SLOT_FREE, Appointment, EmailOutbox, Prescription, Slot
from app.routers import integrations
from app.services import booking, email, reminders
from app.services.llm.base import call_with_timeout


def future_slots(doctor_id, make_slot, n):
    base = (utcnow() + dt.timedelta(days=3)).replace(microsecond=0)
    return [make_slot(doctor_id, when=base + dt.timedelta(minutes=30 * i)).id for i in range(n)]


def booked(db, patient_id, slot_id):
    appt = booking.hold_slot(db, patient_id, slot_id)
    return booking.confirm_appointment(db, patient_id, appt.id).id


def test_oauth_state_is_not_a_login(client, users):
    admin = users(role="admin")
    state = integrations._state_token(admin.id, "nonce")
    assert client.get("/api/admin/patients", headers={"Authorization": f"Bearer {state}"}).status_code == 401
    assert "verifier" not in str(jwt.decode(state, options={"verify_signature": False}))
    assert integrations._state_user(state, "nonce") == admin.id
    assert integrations._state_user(state, "another browser") is None
    assert integrations._state_user(state, "") is None


def test_token_without_access_type_is_refused(client, users):
    from app.config import settings

    admin = users(role="admin")
    token = jwt.encode({"sub": str(admin.id), "exp": utcnow() + dt.timedelta(hours=1)},
                       settings.SECRET_KEY, algorithm="HS256")
    assert client.get("/api/admin/stats", headers={"Authorization": f"Bearer {token}"}).status_code == 401


@pytest.mark.parametrize("kwargs", [
    {"ENV": "production", "SECRET_KEY": DEFAULT_SECRET},
    {"ENV": "production", "SECRET_KEY": "short"},
    {"DATABASE_URL": "postgresql://u:p@host/db", "SECRET_KEY": DEFAULT_SECRET},
])
def test_deployment_refuses_a_weak_secret(kwargs):
    with pytest.raises(RuntimeError):
        Settings(_env_file=None, **kwargs).require_safe_secret()


def test_stale_cancel_cannot_free_someone_elses_slot(db, make_doctor, users, make_slot):
    doctor = make_doctor(with_hours=False)
    slot_id, = future_slots(doctor.id, make_slot, 1)
    first_patient, second_patient = users().id, users().id
    appt_id = booked(db, first_patient, slot_id)

    with SessionLocal() as stale, SessionLocal() as other:
        keep = stale.get(Appointment, appt_id)  # read before the other request acts
        booking.cancel_appointment(other, appt_id, by_user_id=first_patient)
        booked(other, second_patient, slot_id)
        booking.cancel_appointment(stale, appt_id, by_user_id=first_patient)
        assert keep is not None

    with SessionLocal() as check:
        slot = check.get(Slot, slot_id)
        assert (slot.status, slot.held_by) == (SLOT_BOOKED, second_patient)


def test_stale_reschedule_cannot_take_a_second_slot(db, make_doctor, users, make_slot):
    doctor = make_doctor(with_hours=False)
    old, x, y = future_slots(doctor.id, make_slot, 3)
    patient = users().id
    appt_id = booked(db, patient, old)

    with SessionLocal() as stale, SessionLocal() as other:
        keep = stale.get(Appointment, appt_id)
        booking.reschedule_appointment(other, patient, appt_id, x)
        with pytest.raises(Conflict):
            booking.reschedule_appointment(stale, patient, appt_id, y)
        assert keep is not None

    with SessionLocal() as check:
        assert [check.get(Slot, i).status for i in (old, x, y)] == [SLOT_FREE, SLOT_BOOKED, SLOT_FREE]


def test_hold_limit(db, make_doctor, users, make_slot):
    doctor = make_doctor(with_hours=False)
    ids = future_slots(doctor.id, make_slot, 4)
    patient = users().id
    for slot_id in ids[:3]:
        booking.hold_slot(db, patient, slot_id)
    with pytest.raises(Conflict):
        booking.hold_slot(db, patient, ids[3])


def test_simultaneous_completion_saves_one_prescription(db, make_doctor, users, make_slot, auth, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    # The slots are days ahead; completing a visit that early is normally refused.
    monkeypatch.setattr(settings, "COMPLETE_EARLY_GRACE_MINUTES", 60 * 24 * 7)

    doctor = make_doctor(with_hours=False)
    patient = users().id
    body = {"doctor_notes": "n", "prescriptions": [{"medication_name": "M", "frequency": "twice daily",
                                                    "duration_days": 3}]}
    headers = auth(doctor.user)
    for slot_id in future_slots(doctor.id, make_slot, 3):
        appt_id = booked(db, patient, slot_id)
        gate = threading.Barrier(4)

        def complete():
            gate.wait()
            TestClient(app).post(f"/api/visits/appointments/{appt_id}/complete", json=body, headers=headers)

        threads = [threading.Thread(target=complete) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        with SessionLocal() as check:
            assert check.query(Prescription).filter_by(appointment_id=appt_id).count() == 1


@pytest.mark.parametrize("text, per_day, every", [
    ("once daily", 1, 1), ("daily after food", 1, 1), ("twice a day", 2, 1), ("b.d.", 2, 1), ("TDS", 3, 1),
    ("1-0-1", 2, 1), ("1-0-0-1", 2, 1), ("every 8 hours", 2, 1), ("at bedtime", 1, 1),
    ("once a week", 1, 7), ("weekly", 1, 7), ("every other day", 1, 2), ("every 2 days", 1, 2),
    ("every 2 weeks", 1, 14), ("every 48 hours", 1, 2),
])
def test_understood_frequencies(text, per_day, every):
    schedule = reminders.parse_schedule(text)
    assert (len(schedule.times), schedule.every_days, schedule.understood) == (per_day, every, True)


@pytest.mark.parametrize("text", ["monthly", "twice a week", "3 times a week", "once a month", "0-0-0", "",
                                  "twice daily then once daily", "with food", "weekly twice", "taper"])
def test_unfamiliar_frequencies_schedule_nothing(text):
    schedule = reminders.parse_schedule(text)
    assert schedule.times == () and not schedule.understood


def test_as_needed_is_understood_and_silent():
    for text in ("PRN", "as needed", "SOS"):
        assert reminders.parse_schedule(text) == reminders.Schedule()


def test_weekly_reminders_are_a_week_apart_and_extend(db, make_doctor, users, make_slot, monkeypatch):
    doctor = make_doctor(with_hours=False)
    slot_id, = future_slots(doctor.id, make_slot, 1)
    patient = users().id
    appt_id = booked(db, patient, slot_id)
    presc = Prescription(appointment_id=appt_id, patient_id=patient, doctor_id=doctor.id, medication_name="M",
                         frequency="once a week", times_per_day=1, duration_days=70,
                         start_date=utcnow().date() + dt.timedelta(days=1))
    db.add(presc)
    db.commit()
    first = reminders.generate_reminders(db, presc)
    assert 4 <= first <= 5
    later = utcnow() + dt.timedelta(days=28)
    monkeypatch.setattr(reminders, "utcnow", lambda: later)
    assert reminders.extend_reminders(db) >= 3
    db.refresh(presc)
    days = sorted(r.scheduled_at.date() for r in presc.reminders)
    assert {(b - a).days for a, b in zip(days, days[1:])} == {7}


def test_one_outbox_row_is_sent_once(monkeypatch):
    sent = []
    monkeypatch.setattr(email, "send_message", lambda *a, **k: (time.sleep(0.3), sent.append(a[0])))
    with SessionLocal() as s:
        row = EmailOutbox(to_email="x@t.test", subject="s", body_text="b", kind="k", status="pending",
                          max_attempts=5, dedupe_key="once")
        s.add(row)
        s.commit()
        row_id = row.id
    threads = [threading.Thread(target=email.deliver_outbox, args=(row_id,)) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sent == ["x@t.test"]


def test_ai_timeout_returns_on_time():
    started = time.monotonic()
    with pytest.raises(Exception):
        call_with_timeout(lambda: time.sleep(3), 0.3)
    assert time.monotonic() - started < 1.5


def test_losing_a_race_with_redis_up_is_a_conflict_not_a_crash(monkeypatch, fake_redis):
    from app.infra import locks

    monkeypatch.setattr(locks, "get_redis", lambda: fake_redis)
    with pytest.raises(Conflict):
        with locks.slot_lock(1) as got:
            assert got
            raise Conflict("Slot was just taken")


def test_lock_fails_open_when_redis_errors(monkeypatch):
    from app.infra import locks

    class Broken:
        def set(self, *args, **kwargs):
            raise ConnectionError("down")

    monkeypatch.setattr(locks, "get_redis", lambda: Broken())
    with locks.slot_lock(1) as got:
        assert got

