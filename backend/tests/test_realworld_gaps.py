"""Real-life gap fixes: prescribing safety, consent, data rights, partial-day
blocks, walk-in booking, one-tap reminders, invoices, nudges, RBAC matrix."""
from __future__ import annotations

import datetime as dt
import re

import pytest

from app.config import settings
from app.database import utcnow
from app.models import (
    APPT_CANCELLED,
    APPT_CONFIRMED,
    AuditLog,
    DoctorBlock,
    EmailOutbox,
    MedicationReminder,
    PatientProfile,
    Prescription,
    SLOT_BLOCKED,
    SLOT_BOOKED,
    SLOT_FREE,
    Appointment,
    Slot,
    Summary,
    User,
)
from app.services import booking
from app.services.llm.safety import assess_urgency, normalise_for_rules

H = dt.timedelta


def _past_confirmed(db, doctor, patient, allergies=None, current_meds=None, intake=None):
    when = utcnow() - H(minutes=10)
    slot = Slot(doctor_id=doctor.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    appt = Appointment(slot_id=slot.id, doctor_id=doctor.id, patient_id=patient.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30), symptoms="fever", intake_json=intake)
    db.add(appt)
    if allergies is not None or current_meds is not None:
        db.add(PatientProfile(user_id=patient.id, allergies=allergies, current_medications=current_meds))
    db.commit(); db.refresh(appt)
    return appt


def _rx(*names, **kw):
    return {"medication_name": names[0], "dosage": kw.get("dosage", "500 mg"), "frequency": "twice daily",
            "duration_days": 5}


def _complete(client, auth, doctor, appt, rx, **extra):
    body = {"doctor_notes": "Review in a week.", "prescriptions": rx, **extra}
    return client.post(f"/api/visits/appointments/{appt.id}/complete", json=body, headers=auth(doctor.user))


# =============================================================== triage robustness
from tests.eval.triage_cases import ROBUST_CASES  # noqa: E402

_R = {"Low": 0, "Medium": 1, "High": 2}


def test_robust_set_never_undertriages_and_scores_90_plus():
    under = [t for t, lo, hi in ROBUST_CASES if _R[assess_urgency(t)[0]] < _R[lo]]
    assert not under, under
    ok = sum(1 for t, lo, hi in ROBUST_CASES if _R[lo] <= _R[assess_urgency(t)[0]] <= _R[hi])
    assert ok / len(ROBUST_CASES) >= 0.90


def test_typo_correction_is_conservative():
    assert "chest" in normalise_for_rules("severe chets pian")
    assert normalise_for_rules("breast lump check") == "breast lump check"  # real word, not 'breath'
    assert assess_urgency("breast feeding advice")[0] == "Low"


def test_negation_scope_is_a_few_words_not_the_whole_sentence():
    assert assess_urgency("no appetite for days and now severe chest pain")[0] == "High"
    assert assess_urgency("no chest pain, no fainting and no breathing trouble")[0] != "High"
    assert assess_urgency("seene mein dard nahi hai")[0] != "High"


# ======================================================================= prescribing
def test_penicillin_allergy_blocks_amoxicillin_and_override_needs_a_reason(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p, allergies="Penicillin")

    r = _complete(client, auth, d, appt, [_rx("Amoxicillin")])
    assert r.status_code == 409
    f = r.json()["findings"][0]
    assert f["level"] == "block" and f["kind"] == "allergy"
    db.expire_all()
    assert db.get(Appointment, appt.id).status == APPT_CONFIRMED  # nothing was saved

    no_reason = _complete(client, auth, d, appt, [_rx("Amoxicillin")], acknowledge_warnings=True)
    assert no_reason.status_code == 400

    ok = _complete(client, auth, d, appt, [_rx("Amoxicillin")], acknowledge_warnings=True,
                   override_reason="Allergy was a childhood rash; graded challenge done")
    assert ok.status_code == 200 and ok.json()["safety_findings"][0]["kind"] == "allergy"
    assert db.query(AuditLog).filter_by(action="override_prescribing_warning", patient_id=p.id).count() == 1


def test_cross_reactivity_warns_but_does_not_block(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p, allergies="penicillin")
    r = _complete(client, auth, d, appt, [_rx("Cefixime")])
    assert r.status_code == 200
    assert r.json()["safety_findings"][0]["kind"] == "cross_reactivity"


def test_interaction_with_current_medicines_and_inside_prescription(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p, current_meds="Warfarin 5 mg")
    r = _complete(client, auth, d, appt, [_rx("Ibuprofen")])
    assert r.status_code == 409 and r.json()["findings"][0]["kind"] == "interaction"

    appt2 = _past_confirmed(db, d, users())
    r2 = _complete(client, auth, d, appt2, [_rx("Tramadol"), _rx("Sertraline")])
    assert r2.status_code == 409 and "serotonin" in r2.json()["findings"][0]["message"]


def test_duplicates_warn_and_clean_prescription_has_no_findings(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    r = client.post(f"/api/visits/appointments/{appt.id}/check-prescription", headers=auth(d.user),
                    json={"prescriptions": [_rx("Ibuprofen"), _rx("Diclofenac", dosage="50 mg")]})
    assert [f["kind"] for f in r.json()["findings"]] == ["duplicate"]
    clean = client.post(f"/api/visits/appointments/{appt.id}/check-prescription", headers=auth(d.user),
                        json={"prescriptions": [_rx("Paracetamol")]})
    assert clean.json()["findings"] == []
    assert client.post(f"/api/visits/appointments/{appt.id}/check-prescription", headers=auth(make_doctor().user),
                       json={"prescriptions": []}).status_code == 403


def test_allergy_from_this_visits_intake_counts(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p, intake='{"allergies": "sulfa drugs"}')
    r = _complete(client, auth, d, appt, [_rx("Cotrimoxazole")])
    assert r.status_code == 409 and r.json()["findings"][0]["kind"] == "allergy"


def test_prescription_print_shows_registration_number(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    _complete(client, auth, d, appt, [_rx("Paracetamol")])
    assert "Registration number not on file" in client.get(f"/print/prescription/{appt.id}", headers=auth(d.user)).text
    admin = users(role="admin")
    client.patch(f"/api/admin/doctors/{d.id}", json={"registration_no": "MH-12345", "qualifications": "MBBS, MD"},
                 headers=auth(admin))
    page = client.get(f"/print/prescription/{appt.id}", headers=auth(d.user)).text
    assert "Reg. No. MH-12345" in page and "MBBS, MD" in page and "not on file" not in page


# ======================================================================= consent & privacy
class _Spy:
    name, model = "spy", "spy-1"

    def __init__(self):
        self.called = False

    def available(self):
        return True

    def previsit(self, prompt, system):
        from app.schemas import PreVisitSummary

        self.called = True
        return PreVisitSummary(urgency_level="Low", chief_complaint="x", suggested_questions=["a"])


def test_symptom_text_goes_to_the_llm_only_with_consent(client, db, users, make_doctor, make_slot, auth, monkeypatch):
    from app.services.llm import service

    spy = _Spy()
    monkeypatch.setattr(service, "get_provider", lambda: spy)
    d, p = make_doctor(), users()
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=3)).id)

    r = client.post(f"/api/appointments/{appt.id}/symptoms", json={"symptoms": "sore throat"}, headers=auth(p))
    assert r.status_code == 200 and r.json()["ai_consented"] is False and r.json()["source"] == "fallback"
    assert spy.called is False

    client.put("/api/profile", json={"ai_consent": True}, headers=auth(p))
    r = client.post(f"/api/appointments/{appt.id}/symptoms", json={"symptoms": "sore throat"}, headers=auth(p))
    assert r.json()["ai_consented"] is True and r.json()["source"] == "ok" and spy.called is True
    assert db.query(PatientProfile).filter_by(user_id=p.id).one().ai_consent_at is not None


def test_history_visible_to_other_doctors_only_if_patient_allows(client, db, users, make_doctor, auth):
    d1, d2, p = make_doctor(), make_doctor(), users()
    old = _past_confirmed(db, d1, p)
    _complete(client, auth, d1, old, [_rx("Paracetamol")])
    cur = _past_confirmed(db, d2, p)

    assert len(client.get(f"/api/visits/appointments/{cur.id}/brief", headers=auth(d2.user)).json()["history"]) == 1
    client.put("/api/profile", json={"share_history": False}, headers=auth(p))
    assert client.get(f"/api/visits/appointments/{cur.id}/brief", headers=auth(d2.user)).json()["history"] == []


# ======================================================================= data rights
def test_export_and_account_deletion(client, db, users, make_doctor, make_slot, auth, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    d, p = make_doctor(), users(password="password123")
    h = auth(p)
    client.put("/api/profile", json={"allergies": "penicillin"}, headers=h)
    client.post("/api/documents", headers=h, files={"file": ("a.png", b"\x89PNG\r\n\x1a\n" + b"0" * 50, "image/png")})
    done = _past_confirmed(db, d, p)
    _complete(client, auth, d, done, [_rx("Paracetamol")])
    future = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=3)).id)
    db.add(EmailOutbox(to_email=p.email, subject="s", body_text="b", kind="k", dedupe_key="x1")); db.commit()

    exp = client.get("/api/profile/export", headers=h)
    assert exp.status_code == 200 and "attachment" in exp.headers["content-disposition"]
    data = exp.json()
    assert data["health_profile"]["allergies"] == "penicillin" and len(data["appointments"]) == 2
    assert data["documents"][0]["filename"] == "a.png"

    body = {"password": "wrong", "confirm": "DELETE"}
    assert client.post("/api/profile/delete-account", json=body, headers=h).status_code == 400
    assert client.post("/api/profile/delete-account", json={"password": "password123", "confirm": "no"},
                       headers=h).status_code == 422
    r = client.post("/api/profile/delete-account", json={"password": "password123", "confirm": "DELETE"}, headers=h)
    assert r.status_code == 200 and r.json()["documents_erased"] == 1 and r.json()["future_appointments_cancelled"] == 1

    db.expire_all()
    u = db.get(User, p.id)
    assert u.is_active is False and u.full_name == "Deleted patient" and u.email.endswith("@deleted.invalid")
    assert db.get(Appointment, future.id).status == APPT_CANCELLED
    assert db.get(Appointment, done.id).status == "completed"          # clinical record retained
    assert db.query(PatientProfile).filter_by(user_id=p.id).count() == 0
    assert db.query(EmailOutbox).filter_by(to_email=p.email).count() == 0
    assert list(tmp_path.iterdir()) == []
    assert client.get("/api/auth/me", headers=h).status_code == 401


# ======================================================================= reminders
def test_dose_prefs_shift_reminders_and_one_tap_ack_is_safe(client, db, users, make_doctor, auth):
    from app.services.reminders import apply_dose_prefs, generate_reminders

    assert apply_dose_prefs([dt.time(9), dt.time(21)], {"morning": "06:30", "night": "23:15"}) == [dt.time(6, 30), dt.time(23, 15)]
    assert apply_dose_prefs([dt.time(8), dt.time(12)], {"morning": "06:30"}) == [dt.time(6, 30), dt.time(12)]

    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    assert client.put("/api/profile", json={"dose_prefs": {"morning": "6:30"}}, headers=auth(p)).status_code == 422
    client.put("/api/profile", json={"dose_prefs": {"morning": "06:30", "night": "23:00"}}, headers=auth(p))
    rx = Prescription(appointment_id=appt.id, patient_id=p.id, doctor_id=d.id, medication_name="Zinc",
                      frequency="twice daily", times_per_day=2, duration_days=3, start_date=dt.date.today() + H(days=1))
    db.add(rx); db.commit()
    generate_reminders(db, rx)
    from zoneinfo import ZoneInfo

    local = {r.scheduled_at.astimezone(ZoneInfo(settings.CLINIC_TZ)).strftime("%H:%M")
             for r in db.query(MedicationReminder).filter_by(prescription_id=rx.id)}
    assert local == {"06:30", "23:00"}

    rem = db.query(MedicationReminder).filter_by(prescription_id=rx.id).first()
    from app.services.quicklinks import ack_url, make_ack_token

    token = ack_url(rem.id).rsplit("/", 1)[1]
    page = client.get(f"/r/{token}")
    assert page.status_code == 200 and "Yes, I took it" in page.text
    db.expire_all()
    assert db.get(MedicationReminder, rem.id).acknowledged_at is None      # a link scanner's GET changes nothing
    assert client.post(f"/r/{token}").status_code == 200
    db.expire_all()
    assert db.get(MedicationReminder, rem.id).acknowledged_at is not None
    assert client.get("/r/not-a-token").status_code == 410
    from app.services.accounts import create_reset_token

    assert client.get(f"/r/{create_reset_token(p)}").status_code == 410     # other token types are rejected


# ======================================================================= partial-day blocks
def test_partial_block_cancels_only_overlap_and_reopens_correctly(db, users, make_doctor, clinic_slot_time):
    d, p1, p2 = make_doctor(), users(), users()
    day, ten = clinic_slot_time(days_ahead=4, hour=10)
    _, eleven = clinic_slot_time(days_ahead=4, hour=11)
    _, fourteen = clinic_slot_time(days_ahead=4, hour=14)
    slots = {}
    for key, t in (("10", ten), ("11", eleven), ("14", fourteen)):
        s = Slot(doctor_id=d.id, start_time=t, end_time=t + H(minutes=30), status=SLOT_FREE)
        db.add(s); db.commit(); slots[key] = s
    a10 = booking.confirm_appointment(db, p1.id, booking.hold_slot(db, p1.id, slots["10"].id).id)
    a14 = booking.confirm_appointment(db, p2.id, booking.hold_slot(db, p2.id, slots["14"].id).id)

    affected = booking.apply_block(db, d.id, day, dt.time(9, 30), dt.time(11, 30), "Surgery")
    assert [a.appointment_id for a in affected] == [a10.id]
    db.expire_all()
    assert db.get(Appointment, a10.id).status == APPT_CANCELLED
    assert db.get(Appointment, a14.id).status == APPT_CONFIRMED              # outside the window: untouched
    assert db.get(Slot, slots["10"].id).status == SLOT_BLOCKED and db.get(Slot, slots["11"].id).status == SLOT_BLOCKED
    assert db.get(Slot, slots["14"].id).status == SLOT_BOOKED

    # regenerating the day never recreates slots inside the blocked window
    from app.services.booking import _generate_rows

    rows = _generate_rows(d, day, [(dt.time(9, 30), dt.time(11, 30))])
    assert all(not (dt.time(9, 30) <= r["start_time"].astimezone(booking._clinic_tz()).time() < dt.time(11, 30)) for r in rows)

    # a whole-day leave overlapping the block: removing the block must not reopen leave slots
    booking.apply_leave(db, d.id, day, "conference")
    block = db.query(DoctorBlock).filter_by(doctor_id=d.id).one()
    assert booking.remove_block(db, d.id, block.id) == []                      # still on leave
    booking.remove_leave(db, d.id, day)
    db.expire_all()
    assert db.get(Slot, slots["10"].id).status == SLOT_FREE


def test_block_endpoint_notifies_and_is_admin_only(client, db, users, make_doctor, clinic_slot_time, auth):
    d, p = make_doctor(), users()
    day, ten = clinic_slot_time(days_ahead=4, hour=10)
    s = Slot(doctor_id=d.id, start_time=ten, end_time=ten + H(minutes=30), status=SLOT_FREE)
    db.add(s); db.commit()
    booking.confirm_appointment(db, p.id, booking.hold_slot(db, p.id, s.id).id)
    body = {"block_date": day.isoformat(), "start_time": "09:00:00", "end_time": "12:00:00", "reason": "OT"}
    assert client.post(f"/api/admin/doctors/{d.id}/blocks", json=body, headers=auth(users())).status_code == 403
    r = client.post(f"/api/admin/doctors/{d.id}/blocks", json=body, headers=auth(users(role="admin")))
    assert r.status_code == 200 and r.json()["cancelled_appointments"] == 1
    assert db.query(EmailOutbox).filter_by(kind="cancellation").count() >= 1


# ======================================================================= walk-in desk
def test_walk_in_new_patient_without_email_is_confirmed_and_queued(client, db, users, make_doctor, auth):
    d = make_doctor()
    when = utcnow() - H(minutes=5)                      # started 5 minutes ago: patient is at the desk
    slot = Slot(doctor_id=d.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_FREE)
    db.add(slot); db.commit()
    staff = users(role="staff")
    r = client.post("/api/staff/walk-in", headers=auth(staff),
                    json={"slot_id": slot.id, "full_name": "Ramesh Kumar", "phone": "+919800000000",
                          "symptoms": "knee pain"})
    assert r.status_code == 201, r.text
    assert r.json()["new_account"] is True and r.json()["checked_in"] is True and r.json()["status"] == "confirmed"
    u = db.get(User, r.json()["patient_id"])
    assert u.email.endswith("@walkin.invalid")
    assert db.query(EmailOutbox).filter(EmailOutbox.to_email.like("%walkin.invalid")).count() == 0   # no mail to a fake address
    appt = db.query(Appointment).one()
    assert appt.booked_by_staff_id == staff.id

    today = client.get("/api/staff/today", headers=auth(staff)).json()
    assert today[0]["token"] == 1 and today[0]["checked_in"] is True

    # patients cannot use the desk
    assert client.post("/api/staff/walk-in", headers=auth(users()), json={"slot_id": slot.id, "full_name": "x"}).status_code == 403


def test_walk_in_existing_patient_and_counter_payment(client, db, users, make_doctor, make_slot, auth, monkeypatch):
    from app.models import PAY_PAID, Payment

    monkeypatch.setattr(settings, "PAYMENTS_ENABLED", True)
    d, existing = make_doctor(), users()
    d.consultation_fee = 40000
    db.commit()
    slot = make_slot(d.id, utcnow() + H(days=1))
    r = client.post("/api/staff/walk-in", headers=auth(users(role="admin")),
                    json={"slot_id": slot.id, "full_name": existing.full_name, "email": existing.email, "check_in": False})
    assert r.status_code == 201 and r.json()["new_account"] is False and r.json()["patient_id"] == existing.id
    pay = db.query(Payment).one()
    assert pay.provider == "counter" and pay.status == PAY_PAID and pay.amount == 40000


# ======================================================================= money
def test_invoice_access_and_refund_credit_note(client, db, users, make_doctor, auth):
    from app.models import PAY_REFUNDED, Payment

    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    pay = Payment(appointment_id=appt.id, patient_id=p.id, amount=50000, provider="razorpay",
                  provider_order_id="o9", status="paid")
    db.add(pay); db.commit()
    page = client.get(f"/print/invoice/{pay.id}", headers=auth(p))
    assert page.status_code == 200 and "INV-" in page.text and "500.00" in page.text and "Exempt" in page.text
    assert client.get(f"/print/invoice/{pay.id}", headers=auth(users())).status_code == 403
    pay.status = PAY_REFUNDED; db.commit()
    assert "credit note" in client.get(f"/print/invoice/{pay.id}", headers=auth(p)).text
    pay.status = "created"; db.commit()
    assert client.get(f"/print/invoice/{pay.id}", headers=auth(p)).status_code == 404

    pay.status = "paid"; db.commit()
    a = client.get("/api/admin/analytics", headers=auth(users(role="admin"))).json()
    assert a["payments"]["collected_minor_units"] == 50000 and a["payments"]["paid_count"] == 1


def test_gst_invoice_splits_tax(client, db, users, make_doctor, auth, monkeypatch):
    from app.models import Payment

    monkeypatch.setattr(settings, "GST_RATE_PERCENT", 18.0)
    monkeypatch.setattr(settings, "CLINIC_GSTIN", "27ABCDE1234F1Z5")
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    pay = Payment(appointment_id=appt.id, patient_id=p.id, amount=11800, provider="razorpay",
                  provider_order_id="o10", status="paid")
    db.add(pay); db.commit()
    text = client.get(f"/print/invoice/{pay.id}", headers=auth(p)).text
    assert "100.00" in text and "18.00" in text and "118.00" in text and "27ABCDE1234F1Z5" in text


# ======================================================================= audit & nudges
def test_admin_reads_of_patient_lists_are_audited(client, db, users, auth):
    admin = users(role="admin")
    client.get("/api/admin/patients", headers=auth(admin))
    assert db.query(AuditLog).filter_by(action="list_patients", actor_id=admin.id).count() == 1


def test_pending_approval_nudge_is_once_per_doctor_per_day(client, db, users, make_doctor, auth):
    from app.tasks.reminders import nudge_pending_approvals_task

    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    _complete(client, auth, d, appt, [_rx("Paracetamol")])
    assert nudge_pending_approvals_task() == 0                       # too fresh
    s = db.query(Summary).filter_by(appointment_id=appt.id).one()
    s.created_at = utcnow() - H(hours=settings.SUMMARY_NUDGE_HOURS + 1); db.commit()
    assert nudge_pending_approvals_task() == 1
    nudge_pending_approvals_task()
    assert db.query(EmailOutbox).filter_by(kind="approval_nudge").count() == 1   # deduped
    client.post(f"/api/visits/appointments/{appt.id}/summary/approve", json={}, headers=auth(d.user))
    assert nudge_pending_approvals_task() == 0                       # approved: nothing to nudge


# ======================================================================= RBAC matrix (permanent)
_SKIP = {"/api/auth/login", "/api/auth/register", "/api/auth/forgot", "/api/auth/reset", "/api/auth/logout",
         "/api/payments/webhook", "/api/integrations/google/callback", "/healthz", "/readyz", "/metrics",
         "/api/auth/logout-all", "/api/auth/change-password", "/api/admin/users/{user_id}/active",
         "/api/profile/delete-account"}

# endpoint -> the roles that must NOT be denied by the role guard. Everyone else must get 401/403.
_ALLOWED = {
    ("GET", "/api/admin/analytics"): {"admin"},
    ("POST", "/api/admin/staff"): {"admin"},
    ("POST", "/api/admin/doctors/{doctor_id}/blocks"): {"admin"},
    ("GET", "/api/admin/audit"): {"admin"},
    ("POST", "/api/appointments/hold"): {"patient"},
    ("POST", "/api/appointments/{appointment_id}/confirm"): {"patient"},
    ("GET", "/api/profile/export"): {"patient"},
    ("POST", "/api/ai/ask"): {"patient"},
    ("POST", "/api/ai/draft-notes"): {"doctor"},
    ("GET", "/api/visits/schedule"): {"doctor"},
    ("POST", "/api/visits/appointments/{appointment_id}/complete"): {"doctor"},
    ("POST", "/api/visits/appointments/{appointment_id}/check-prescription"): {"doctor"},
    ("POST", "/api/visits/appointments/{appointment_id}/summary/approve"): {"doctor"},
    ("GET", "/api/visits/pending-approvals"): {"doctor"},
    ("GET", "/api/staff/today"): {"doctor", "admin", "staff"},
    ("POST", "/api/staff/walk-in"): {"admin", "staff"},
    ("POST", "/api/staff/appointments/{appointment_id}/no-show"): {"doctor", "admin", "staff"},
    ("POST", "/api/payments/verify"): {"patient"},
    ("GET", "/api/documents"): {"patient"},
    ("GET", "/api/waitlist"): {"patient"},
    ("GET", "/api/admin/settings"): {"admin"},
    ("PUT", "/api/admin/settings"): {"admin"},
    ("DELETE", "/api/admin/settings/{key}"): {"admin"},
    ("GET", "/api/reference/drugs"): {"doctor", "admin", "staff"},
    ("GET", "/api/reference/icd"): {"doctor", "admin"},
    ("POST", "/api/admin/reference/import-drugs"): {"admin"},
    ("POST", "/api/admin/reference/interactions"): {"admin"},
    ("GET", "/api/admin/reference/summary"): {"admin"},
    ("POST", "/api/visits/appointments/{appointment_id}/vitals"): {"doctor", "admin", "staff"},
    ("GET", "/api/visits/appointments/{appointment_id}/vitals"): {"doctor", "admin", "staff"},
    ("POST", "/api/appointments/{appointment_id}/vitals"): {"patient"},
    ("GET", "/api/profile/vitals"): {"patient"},
}


@pytest.fixture
def role_tokens(db, users, make_doctor):
    from app.security import create_access_token

    doc = make_doctor()
    return {
        "patient": {"Authorization": "Bearer " + create_access_token(users())},
        "doctor": {"Authorization": "Bearer " + create_access_token(doc.user)},
        "admin": {"Authorization": "Bearer " + create_access_token(users(role="admin"))},
        "staff": {"Authorization": "Bearer " + create_access_token(users(role="staff"))},
    }


def _calls(client):
    for path, ops in client.app.openapi()["paths"].items():
        for method in ops:
            if method in ("get", "post", "put", "patch", "delete") and path not in _SKIP and not path.startswith("/docs"):
                yield method.upper(), path


def test_rbac_matrix_every_endpoint_requires_authentication(client):
    leaks = []
    for method, path in _calls(client):
        r = client.request(method, re.sub(r"\{[^}]+\}", "1", path), json={})
        if r.status_code not in (401, 403):
            leaks.append((method, path, r.status_code))
    assert not leaks, f"reachable without logging in: {leaks}"


def test_rbac_matrix_role_expectations(client, role_tokens):
    wrong = []
    for (method, path), allowed in _ALLOWED.items():
        url = re.sub(r"\{[^}]+\}", "1", path)
        for role, headers in role_tokens.items():
            denied = client.request(method, url, headers=headers, json={}).status_code in (401, 403)
            if denied == (role in allowed):
                wrong.append((method, path, role, "denied" if denied else "allowed"))
    assert not wrong, f"RBAC drift: {wrong}"
