"""Workflow features: booking guard rails, waitlist, follow-up loop, no-show,
cancellation policy, teleconsult, timeline, profile / dependents, reminders."""
from __future__ import annotations

import datetime as dt

import pytest

from app.errors import Conflict
from app.models import (
    APPT_CANCELLED,
    APPT_CONFIRMED,
    APPT_NO_SHOW,
    FU_BOOKED,
    FU_PENDING,
    SLOT_BOOKED,
    SLOT_FREE,
    WL_FULFILLED,
    WL_OFFERED,
    Appointment,
    FollowUp,
    PatientProfile,
    Slot,
    WaitlistEntry,
)
from app.services import booking, events, followups, waitlist
from app.database import utcnow

H = dt.timedelta


# ---------------------------------------------------------------- guard rails
def test_patient_cannot_hold_overlapping_slots(db, users, make_doctor, make_slot):
    d1, d2, p = make_doctor(), make_doctor(), users()
    when = utcnow() + H(days=3)
    s1, s2 = make_slot(d1.id, when), make_slot(d2.id, when)
    booking.hold_slot(db, p.id, s1.id)
    with pytest.raises(Conflict, match="overlaps"):
        booking.hold_slot(db, p.id, s2.id)


def test_patient_active_appointment_cap(db, users, make_doctor, make_slot, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "MAX_ACTIVE_APPOINTMENTS", 2)
    d, p = make_doctor(), users()
    base = utcnow() + H(days=3)
    for i in range(2):
        booking.hold_slot(db, p.id, make_slot(d.id, base + H(hours=i)).id)
    with pytest.raises(Conflict, match="active appointments"):
        booking.hold_slot(db, p.id, make_slot(d.id, base + H(hours=5)).id)


def test_teleconsult_only_when_doctor_offers_it(db, users, make_doctor, make_slot):
    d, p = make_doctor(), users()
    s = make_slot(d.id, utcnow() + H(days=3))
    with pytest.raises(Conflict, match="teleconsult"):
        booking.hold_slot(db, p.id, s.id, visit_type="teleconsult")
    d.teleconsult_enabled = True
    db.commit()
    appt = booking.hold_slot(db, p.id, s.id, visit_type="teleconsult")
    assert appt.meeting_url.startswith("https://meet.jit.si/hcv-")


def test_cannot_book_for_someone_elses_dependent(db, users, make_doctor, make_slot):
    from app.errors import Forbidden
    from app.models import Dependent

    d, a, b = make_doctor(), users(), users()
    dep = Dependent(owner_id=a.id, full_name="Kid", relation="child")
    db.add(dep); db.commit()
    with pytest.raises(Forbidden):
        booking.hold_slot(db, b.id, make_slot(d.id, utcnow() + H(days=3)).id, dependent_id=dep.id)


# ------------------------------------------------------------ cancel policy
def _confirmed(db, doctor, patient, start):
    slot = Slot(doctor_id=doctor.id, start_time=start, end_time=start + H(minutes=30), status=SLOT_FREE)
    db.add(slot); db.commit()
    appt = booking.hold_slot(db, patient.id, slot.id)
    return booking.confirm_appointment(db, patient.id, appt.id)


def test_late_cancellation_is_flagged_and_logged(db, users, make_doctor):
    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(hours=1))
    cancelled = booking.cancel_appointment(db, appt.id, by_user_id=p.id)
    assert cancelled.status == APPT_CANCELLED and cancelled.late_cancel is True
    assert cancelled.cancelled_by == "patient"
    types = [e["type"] for e in events.timeline(db, appt.id)]
    assert types == ["held", "confirmed", "cancelled"]


def test_early_cancellation_is_not_late(db, users, make_doctor):
    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(days=2))
    assert booking.cancel_appointment(db, appt.id, by_user_id=p.id).late_cancel is False


# ------------------------------------------------------------------ no-show
def test_no_show_flow(db, users, make_doctor):
    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(days=2))
    with pytest.raises(Conflict, match="Too early"):
        booking.mark_no_show(db, appt.id, d.user_id)

    appt.scheduled_start = utcnow() - H(minutes=30)
    db.commit()
    done = booking.mark_no_show(db, appt.id, d.user_id)
    assert done.status == APPT_NO_SHOW
    prof = db.query(PatientProfile).filter_by(user_id=p.id).one()
    assert prof.no_show_count == 1


def test_checked_in_patient_cannot_be_no_show(db, users, make_doctor):
    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(days=2))
    booking.check_in(db, appt.id, d.user_id)
    appt.scheduled_start = utcnow() - H(hours=1)
    db.commit()
    with pytest.raises(Conflict, match="checked in"):
        booking.mark_no_show(db, appt.id, d.user_id)


def test_staff_endpoints_enforce_roles(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    other_doc = make_doctor()
    appt = _confirmed(db, d, p, utcnow() + H(days=2))
    # patient: forbidden
    assert client.post(f"/api/staff/appointments/{appt.id}/check-in", headers=auth(p)).status_code == 403
    # a different doctor: forbidden
    assert client.post(f"/api/staff/appointments/{appt.id}/check-in", headers=auth(other_doc.user)).status_code == 403
    # owning doctor: ok
    assert client.post(f"/api/staff/appointments/{appt.id}/check-in", headers=auth(d.user)).status_code == 200
    # staff role: ok
    staff = users(role="staff")
    assert client.post(f"/api/staff/appointments/{appt.id}/check-in", headers=auth(staff)).status_code == 200


# ----------------------------------------------------------------- waitlist
def test_waitlist_offer_on_cancellation_and_fulfilment(db, users, make_doctor, clinic_slot_time):
    d, p1, p2 = make_doctor(), users(), users()
    local_day, start = clinic_slot_time(days_ahead=3)
    appt = _confirmed(db, d, p1, start)
    slot_id = appt.slot_id

    entry = waitlist.join(db, p2.id, d.id, local_day, local_day)
    booking.cancel_appointment(db, appt.id, by_user_id=p1.id)
    offered_id = waitlist.offer_for_slot(db, slot_id)
    assert offered_id is not None

    db.expire_all()
    assert db.get(WaitlistEntry, entry.id).status == WL_OFFERED
    held = db.get(Appointment, offered_id)
    assert held.patient_id == p2.id and held.status == "holding"

    booking.confirm_appointment(db, p2.id, offered_id)
    waitlist.on_confirmed(db, offered_id)
    db.expire_all()
    assert db.get(WaitlistEntry, entry.id).status == WL_FULFILLED


def test_waitlist_ignores_non_matching_dates_and_doctors(db, users, make_doctor, clinic_slot_time):
    d, other, p1, p2 = make_doctor(), make_doctor(), users(), users()
    local_day, start = clinic_slot_time(days_ahead=3)
    appt = _confirmed(db, d, p1, start)
    waitlist.join(db, p2.id, other.id, local_day, local_day)                      # wrong doctor
    waitlist.join(db, p2.id, d.id, local_day + H(days=5), local_day + H(days=6))  # wrong dates
    slot_id = appt.slot_id
    booking.cancel_appointment(db, appt.id, by_user_id=p1.id)
    assert waitlist.offer_for_slot(db, slot_id) is None


def test_expired_waitlist_offer_lapses_and_passes_to_next(db, users, make_doctor, clinic_slot_time):
    d, p1, p2, p3 = make_doctor(), users(), users(), users()
    local_day, start = clinic_slot_time(days_ahead=3)
    appt = _confirmed(db, d, p1, start)
    waitlist.join(db, p2.id, d.id, local_day, local_day)
    waitlist.join(db, p3.id, d.id, local_day, local_day)
    slot_id = appt.slot_id
    booking.cancel_appointment(db, appt.id, by_user_id=p1.id)
    first = waitlist.offer_for_slot(db, slot_id)
    # p2's hold lapses
    slot = db.get(Slot, slot_id)
    slot.hold_expires_at = utcnow() - H(minutes=1)
    db.commit()
    freed: list[int] = []
    expired = booking.expire_stale_holds(db, freed)
    assert expired == [first] and freed == [slot_id]
    waitlist.on_holds_expired(db, expired)
    second = waitlist.offer_for_slot(db, slot_id)
    assert db.get(Appointment, second).patient_id == p3.id


# ---------------------------------------------------------------- follow-ups
def test_followup_lifecycle_and_reminders(client, db, users, make_doctor, auth, clinic_slot_time):
    d, p = make_doctor(), users()
    when = utcnow() - H(minutes=10)
    slot = Slot(doctor_id=d.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    appt = Appointment(slot_id=slot.id, doctor_id=d.id, patient_id=p.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30), symptoms="cough")
    db.add(appt); db.commit()

    r = client.post(
        f"/api/visits/appointments/{appt.id}/complete",
        json={"doctor_notes": "Cough settling. Review if persists.", "follow_up_days": 7,
              "follow_up_reason": "Check chest"},
        headers=auth(d.user),
    )
    assert r.status_code == 200, r.text
    fu_id = r.json()["follow_up"]["id"]

    mine = client.get("/api/followups", headers=auth(p)).json()
    assert mine[0]["status"] == FU_PENDING and mine[0]["reason"] == "Check chest"

    # reminders: due-2 days heads-up, due, +3, +7 then escalation; one stage per run
    fu = db.get(FollowUp, fu_id)
    sent = 0
    for offset in (-3, -2, 0, 3, 7):
        sent += followups.dispatch_due(db, fu.due_date + H(days=offset))
        db.expire_all()
    assert sent == 4
    fu = db.get(FollowUp, fu_id)
    assert fu.reminders_sent == 4 and fu.escalated_to_doctor is True
    # running again changes nothing
    assert followups.dispatch_due(db, fu.due_date + H(days=30)) == 0


def test_booking_a_followup_links_and_releases_it(db, users, make_doctor, make_slot):
    d, p = make_doctor(), users()
    origin = _confirmed(db, d, p, utcnow() + H(days=1))
    fu = FollowUp(origin_appointment_id=origin.id, patient_id=p.id, doctor_id=d.id,
                  due_date=dt.date.today() + H(days=7))
    db.add(fu); db.commit()

    other_doc = make_doctor()
    with pytest.raises(Conflict, match="same doctor"):
        booking.hold_slot(db, p.id, make_slot(other_doc.id, utcnow() + H(days=8)).id, follow_up_id=fu.id)

    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=8)).id, follow_up_id=fu.id)
    db.refresh(fu)
    assert fu.status == FU_BOOKED and fu.booked_appointment_id == appt.id
    booking.cancel_appointment(db, appt.id, by_user_id=p.id)
    db.refresh(fu)
    assert fu.status == FU_PENDING and fu.booked_appointment_id is None


# --------------------------------------------------- profile / dependents API
def test_profile_dependents_and_notification_preference(client, db, users, auth):
    p = users()
    h = auth(p)
    r = client.put("/api/profile", json={"allergies": "penicillin", "date_of_birth": "1990-05-01"}, headers=h)
    assert r.status_code == 200 and r.json()["allergies"] == "penicillin"

    # SMS requires a phone number
    assert client.put("/api/profile", json={"notify_channel": "sms"}, headers=h).status_code == 422
    r = client.put("/api/profile", json={"phone": "+919876543210", "notify_channel": "whatsapp"}, headers=h)
    assert r.status_code == 200 and r.json()["notify_channel"] == "whatsapp"

    dep = client.post("/api/profile/dependents", json={"full_name": "Aarav", "relation": "child"}, headers=h).json()
    assert [x["full_name"] for x in client.get("/api/profile/dependents", headers=h).json()] == ["Aarav"]
    other = users()
    assert client.delete(f"/api/profile/dependents/{dep['id']}", headers=auth(other)).status_code == 403
    assert client.delete(f"/api/profile/dependents/{dep['id']}", headers=h).status_code == 204


def test_whatsapp_users_get_an_extra_channel_message(db, users):
    from app.models import EmailOutbox
    from app.services import notify_flow

    p = users()
    p.phone, p.notify_channel = "+919876543210", "whatsapp"
    db.commit()
    notify_flow.send_to_user(p, subject="Hi", text="there", kind="test", dedupe_key="t:1")
    channels = sorted(r.channel for r in db.query(EmailOutbox).filter(EmailOutbox.kind == "test"))
    assert channels == ["email", "whatsapp"]


# --------------------------------------------------------------- reminders
def test_frequency_parser_uses_whole_words():
    from app.services.reminders import parse_frequency

    assert parse_frequency("after food")[1] is False          # "od" inside "food" must not match
    assert len(parse_frequency("BD")[0]) == 2
    assert len(parse_frequency("twice daily")[0]) == 2
    assert parse_frequency("at night")[0][0].hour == 21
    assert parse_frequency("PRN")[0] == []


def test_reminders_extend_beyond_thirty_days(db, users, make_doctor):
    from app.models import MedicationReminder, Prescription
    from app.services.reminders import generate_reminders

    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(days=1))
    rx = Prescription(appointment_id=appt.id, patient_id=p.id, doctor_id=d.id, medication_name="Metformin",
                      frequency="once daily", times_per_day=1, duration_days=90,
                      start_date=dt.date.today() - H(days=40))
    db.add(rx); db.commit()
    created = generate_reminders(db, rx)
    assert 25 <= created <= 31           # window starts today, not 40 days ago
    assert db.query(MedicationReminder).filter_by(prescription_id=rx.id).count() == created
    assert generate_reminders(db, rx) == 0   # idempotent


def test_reminder_ack_and_adherence(client, db, users, make_doctor, auth):
    from app.models import MedicationReminder, Prescription

    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(days=1))
    rx = Prescription(appointment_id=appt.id, patient_id=p.id, doctor_id=d.id, medication_name="Zinc",
                      frequency="once daily", times_per_day=1, duration_days=5, start_date=dt.date.today())
    db.add(rx); db.commit()
    r1 = MedicationReminder(prescription_id=rx.id, patient_id=p.id, scheduled_at=utcnow() - H(hours=5))
    r2 = MedicationReminder(prescription_id=rx.id, patient_id=p.id, scheduled_at=utcnow() - H(hours=2))
    db.add_all([r1, r2]); db.commit()

    assert client.post(f"/api/reminders/{r1.id}/ack", headers=auth(users())).status_code == 403
    assert client.post(f"/api/reminders/{r1.id}/ack", headers=auth(p)).status_code == 200
    body = client.get("/api/reminders/mine", headers=auth(p)).json()
    assert body["adherence_14d"] == 0.5


# ----------------------------------------------------- timeline + brief + audit
def test_timeline_visibility_and_brief_is_audited(client, db, users, make_doctor, auth):
    from app.models import AuditLog

    d, p = make_doctor(), users()
    appt = _confirmed(db, d, p, utcnow() + H(days=2))
    stranger = users()
    assert client.get(f"/api/appointments/{appt.id}/timeline", headers=auth(stranger)).status_code == 403
    tl = client.get(f"/api/appointments/{appt.id}/timeline", headers=auth(p)).json()
    assert [e["type"] for e in tl["events"]] == ["held", "confirmed"]

    r = client.get(f"/api/visits/appointments/{appt.id}/brief", headers=auth(d.user))
    assert r.status_code == 200 and r.json()["patient"]["relation"] == "self"
    assert db.query(AuditLog).filter_by(action="view_brief", patient_id=p.id).count() == 1
    other = make_doctor()
    assert client.get(f"/api/visits/appointments/{appt.id}/brief", headers=auth(other.user)).status_code == 403
