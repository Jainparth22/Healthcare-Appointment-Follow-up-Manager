"""Payments (gate, signature, webhook, refunds), documents, printable Rx, metrics."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json

import pytest

from app.config import settings
from app.database import utcnow
from app.errors import PaymentRequired
from app.models import (
    APPT_CONFIRMED,
    PAY_PAID,
    PAY_REFUNDED,
    SLOT_BOOKED,
    Appointment,
    Payment,
    Slot,
)
from app.services import booking, payments

H = dt.timedelta


@pytest.fixture
def paid_setup(db, users, make_doctor, make_slot, monkeypatch):
    monkeypatch.setattr(settings, "PAYMENTS_ENABLED", True)
    monkeypatch.setattr(settings, "PAYMENT_PROVIDER", "mock")
    d, p = make_doctor(), users()
    d.consultation_fee = 50000
    db.commit()
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=4)).id)
    return d, p, appt


def _pay(client, auth, p, appt):
    order = client.post(f"/api/payments/appointments/{appt.id}/order", headers=auth(p)).json()
    sig = payments.checkout_signature(order["order_id"], "pay_123")
    return order, client.post("/api/payments/verify", headers=auth(p),
                              json={"order_id": order["order_id"], "payment_id": "pay_123", "signature": sig})


def test_confirm_blocked_until_paid(client, db, paid_setup, auth):
    d, p, appt = paid_setup
    with pytest.raises(PaymentRequired):
        booking.confirm_appointment(db, p.id, appt.id)
    r = client.post(f"/api/appointments/{appt.id}/confirm", headers=auth(p))
    assert r.status_code == 402

    order, v = _pay(client, auth, p, appt)
    assert v.status_code == 200 and v.json()["status"] == PAY_PAID
    assert client.post(f"/api/appointments/{appt.id}/confirm", headers=auth(p)).status_code == 200


def test_free_doctor_needs_no_payment(db, users, make_doctor, make_slot, monkeypatch):
    monkeypatch.setattr(settings, "PAYMENTS_ENABLED", True)
    d, p = make_doctor(), users()  # fee 0
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=4)).id)
    assert booking.confirm_appointment(db, p.id, appt.id).status == APPT_CONFIRMED


def test_forged_signature_and_other_users_order_rejected(client, db, paid_setup, auth, users):
    d, p, appt = paid_setup
    order = client.post(f"/api/payments/appointments/{appt.id}/order", headers=auth(p)).json()
    bad = client.post("/api/payments/verify", headers=auth(p),
                      json={"order_id": order["order_id"], "payment_id": "pay_1", "signature": "deadbeef"})
    assert bad.status_code == 400
    sig = payments.checkout_signature(order["order_id"], "pay_1")
    other = client.post("/api/payments/verify", headers=auth(users()),
                        json={"order_id": order["order_id"], "payment_id": "pay_1", "signature": sig})
    assert other.status_code == 403
    assert client.post(f"/api/payments/appointments/{appt.id}/order", headers=auth(users())).status_code == 403


def test_order_creation_and_verification_are_idempotent(client, db, paid_setup, auth):
    d, p, appt = paid_setup
    o1 = client.post(f"/api/payments/appointments/{appt.id}/order", headers=auth(p)).json()
    o2 = client.post(f"/api/payments/appointments/{appt.id}/order", headers=auth(p)).json()
    assert o1["order_id"] == o2["order_id"]
    _pay(client, auth, p, appt)
    _, again = _pay_again(client, auth, p, o1)
    assert again.status_code == 200
    assert db.query(Payment).filter_by(appointment_id=appt.id, status=PAY_PAID).count() == 1


def _pay_again(client, auth, p, order):
    sig = payments.checkout_signature(order["order_id"], "pay_123")
    return order, client.post("/api/payments/verify", headers=auth(p),
                              json={"order_id": order["order_id"], "payment_id": "pay_123", "signature": sig})


def test_refund_policy(client, db, paid_setup, auth):
    d, p, appt = paid_setup
    _pay(client, auth, p, appt)
    booking.confirm_appointment(db, p.id, appt.id)

    # early patient cancellation -> refunded
    r = client.post(f"/api/appointments/{appt.id}/cancel", headers=auth(p))
    assert r.status_code == 200
    assert db.query(Payment).filter_by(appointment_id=appt.id).one().status == PAY_REFUNDED


def test_late_patient_cancellation_is_not_refunded(db, users, make_doctor, make_slot, monkeypatch):
    monkeypatch.setattr(settings, "PAYMENTS_ENABLED", True)
    d, p = make_doctor(), users()
    d.consultation_fee = 30000
    db.commit()
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(hours=1)).id)
    db.add(Payment(appointment_id=appt.id, patient_id=p.id, amount=30000, provider="mock",
                   provider_order_id="o1", status=PAY_PAID))
    db.commit()
    booking.confirm_appointment(db, p.id, appt.id)
    cancelled = booking.cancel_appointment(db, appt.id, by_user_id=p.id)
    assert cancelled.late_cancel and payments.refund_for_cancellation(db, cancelled) is False
    assert db.query(Payment).one().status == PAY_PAID


def test_clinic_cancellation_is_always_refunded(db, users, make_doctor, make_slot, monkeypatch):
    monkeypatch.setattr(settings, "PAYMENTS_ENABLED", True)
    d, p = make_doctor(), users()
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(hours=1)).id)
    db.add(Payment(appointment_id=appt.id, patient_id=p.id, amount=30000, provider="mock",
                   provider_order_id="o2", status=PAY_PAID))
    db.commit()
    appt.cancelled_by, appt.late_cancel = "clinic", True
    db.commit()
    assert payments.refund_for_cancellation(db, appt) is True


def test_webhook_requires_valid_signature_and_is_idempotent(client, db, paid_setup, auth, monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "whsec")
    d, p, appt = paid_setup
    order = client.post(f"/api/payments/appointments/{appt.id}/order", headers=auth(p)).json()
    body = json.dumps({"event": "payment.captured",
                       "payload": {"payment": {"entity": {"id": "pay_w", "order_id": order["order_id"]}}}}).encode()
    good = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()

    assert client.post("/api/payments/webhook", content=body, headers={"X-Razorpay-Signature": "bad"}).status_code == 400
    assert client.post("/api/payments/webhook", content=body, headers={"X-Razorpay-Signature": good}).status_code == 200
    assert client.post("/api/payments/webhook", content=body, headers={"X-Razorpay-Signature": good}).status_code == 200
    assert db.query(Payment).filter_by(status=PAY_PAID).count() == 1


# --------------------------------------------------------------- documents
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


def test_document_upload_validation_and_access(client, db, users, make_doctor, auth, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    p, stranger = users(), users()
    h = auth(p)

    # spoofed content-type / extension: bytes decide
    fake = client.post("/api/documents", headers=h, files={"file": ("x.png", b"<script>alert(1)</script>", "image/png")})
    assert fake.status_code == 400
    assert client.post("/api/documents", headers=h, files={"file": ("e.pdf", b"", "application/pdf")}).status_code == 400

    up = client.post("/api/documents", headers=h, files={"file": ("../../etc/passwd.png", PNG, "image/png")})
    assert up.status_code == 201 and up.json()["filename"] == "passwd.png"
    doc_id = up.json()["id"]
    assert (tmp_path / "..").resolve() != tmp_path  # sanity: stored under UPLOAD_DIR only
    assert len(list(tmp_path.iterdir())) == 1

    assert client.get(f"/api/documents/{doc_id}/download", headers=h).status_code == 200
    assert client.get(f"/api/documents/{doc_id}/download", headers=auth(stranger)).status_code == 403
    # a doctor with no relationship to the patient is refused
    assert client.get(f"/api/documents/{doc_id}/download", headers=auth(make_doctor().user)).status_code == 403
    assert client.delete(f"/api/documents/{doc_id}", headers=auth(stranger)).status_code == 403
    assert client.delete(f"/api/documents/{doc_id}", headers=h).status_code == 204
    assert list(tmp_path.iterdir()) == []


def test_treating_doctor_can_download_and_it_is_audited(client, db, users, make_doctor, auth, tmp_path, monkeypatch):
    from app.models import AuditLog

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    d, p = make_doctor(), users()
    when = utcnow() + H(days=1)
    slot = Slot(doctor_id=d.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    db.add(Appointment(slot_id=slot.id, doctor_id=d.id, patient_id=p.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30)))
    db.commit()
    doc_id = client.post("/api/documents", headers=auth(p), files={"file": ("lab.png", PNG, "image/png")}).json()["id"]
    assert client.get(f"/api/documents/{doc_id}/download", headers=auth(d.user)).status_code == 200
    assert db.query(AuditLog).filter_by(action="download_document", patient_id=p.id).count() == 1


def test_upload_size_limit(client, users, auth, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 1)
    big = PNG + b"0" * (1024 * 1024 + 1)
    assert client.post("/api/documents", headers=auth(users()), files={"file": ("b.png", big, "image/png")}).status_code == 400


# ------------------------------------------------------ printable Rx + metrics
def test_prescription_print_is_escaped_and_access_controlled(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    when = utcnow() - H(minutes=10)
    slot = Slot(doctor_id=d.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    appt = Appointment(slot_id=slot.id, doctor_id=d.id, patient_id=p.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30))
    db.add(appt); db.commit()
    client.post(f"/api/visits/appointments/{appt.id}/complete", headers=auth(d.user), json={
        "doctor_notes": "Fever. Review in a week.",
        "prescriptions": [{"medication_name": "<script>x</script>", "dosage": "5 mg", "frequency": "once daily",
                           "duration_days": 2}]})
    # draft not yet released -> patient blocked, doctor allowed
    assert client.get(f"/print/prescription/{appt.id}", headers=auth(p)).status_code == 403
    page = client.get(f"/print/prescription/{appt.id}", headers=auth(d.user))
    assert page.status_code == 200 and "<script>x</script>" not in page.text and "&lt;script&gt;" in page.text
    client.post(f"/api/visits/appointments/{appt.id}/summary/approve", json={}, headers=auth(d.user))
    assert client.get(f"/print/prescription/{appt.id}", headers=auth(p)).status_code == 200
    assert client.get(f"/print/prescription/{appt.id}", headers=auth(users())).status_code == 403


def test_metrics_disabled_by_default_and_token_protected(client, monkeypatch):
    assert client.get("/metrics").status_code == 404
    monkeypatch.setattr(settings, "METRICS_TOKEN", "s3cret")
    assert client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 403
    r = client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200 and "hcv_llm_circuit_open 0" in r.text
