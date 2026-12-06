"""Payments: a small provider abstraction (``mock`` for dev/tests, ``razorpay``
for real money) with server-side signature verification.

Principles:
* the browser is never trusted - a payment counts only after the provider's
  signature (checkout) or webhook (server-to-server) verifies;
* idempotent: re-verifying the same payment, or a replayed webhook, is a no-op;
* a booking requires a PAID payment when the doctor has a fee and
  ``PAYMENTS_ENABLED`` is on (checked inside ``booking.confirm_appointment``);
* refunds follow policy: clinic cancellations and early patient cancellations are
  refunded, late patient cancellations are not.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import BadRequest, Conflict, Forbidden, NotFound
from ..models import (
    PAY_CREATED,
    PAY_PAID,
    PAY_REFUNDED,
    Appointment,
    DoctorProfile,
    Payment,
)
from . import events

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Signatures
# --------------------------------------------------------------------------
def _hmac(secret: str, message: str | bytes) -> str:
    msg = message.encode() if isinstance(message, str) else message
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def _checkout_secret() -> str:
    if settings.PAYMENT_PROVIDER == "razorpay":
        return settings.RAZORPAY_KEY_SECRET
    return settings.SECRET_KEY  # mock provider signs with the app secret


def checkout_signature(order_id: str, payment_id: str) -> str:
    """What the provider would sign: HMAC_SHA256(order_id|payment_id)."""
    return _hmac(_checkout_secret(), f"{order_id}|{payment_id}")


# --------------------------------------------------------------------------
# Queries / rules
# --------------------------------------------------------------------------
def fee_for(db: Session, appt: Appointment) -> int:
    d = db.get(DoctorProfile, appt.doctor_id)
    return d.consultation_fee if d is not None else 0


def payment_required(db: Session, appt: Appointment) -> bool:
    return settings.PAYMENTS_ENABLED and fee_for(db, appt) > 0


def is_paid(db: Session, appointment_id: int) -> bool:
    return db.scalar(
        select(Payment.id).where(Payment.appointment_id == appointment_id, Payment.status == PAY_PAID)
    ) is not None


def ensure_paid_if_required(db: Session, appt: Appointment) -> None:
    if payment_required(db, appt) and not is_paid(db, appt.id):
        from ..errors import PaymentRequired

        raise PaymentRequired("Payment is required to confirm this appointment")


# --------------------------------------------------------------------------
# Orders
# --------------------------------------------------------------------------
def create_order(db: Session, patient_id: int, appointment_id: int) -> dict:
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.patient_id != patient_id:
        raise Forbidden("Not your appointment")
    if appt.status != "holding":
        raise Conflict("Payment is only needed while you are holding a slot")
    amount = fee_for(db, appt)
    if amount <= 0:
        raise BadRequest("This appointment has no fee")
    if is_paid(db, appt.id):
        raise Conflict("This appointment is already paid")

    existing = db.scalar(
        select(Payment).where(Payment.appointment_id == appt.id, Payment.status == PAY_CREATED)
    )
    if existing is not None:  # idempotent: reuse the open order
        return _order_body(existing)

    if settings.PAYMENT_PROVIDER == "razorpay":
        order_id = _razorpay_create_order(amount, f"appt-{appt.id}")
    else:
        order_id = f"mock_order_{uuid.uuid4().hex[:14]}"
    pay = Payment(
        appointment_id=appt.id, patient_id=patient_id, amount=amount,
        provider=settings.PAYMENT_PROVIDER, provider_order_id=order_id,
    )
    db.add(pay)
    db.commit()
    db.refresh(pay)
    return _order_body(pay)


def _order_body(p: Payment) -> dict:
    body = {
        "payment_id": p.id, "provider": p.provider, "order_id": p.provider_order_id,
        "amount": p.amount, "currency": p.currency, "status": p.status,
    }
    if p.provider == "razorpay":
        body["key_id"] = settings.RAZORPAY_KEY_ID
    return body


def verify_checkout(
    db: Session, patient_id: int, order_id: str, provider_payment_id: str, signature: str
) -> Payment:
    pay = db.scalar(select(Payment).where(Payment.provider_order_id == order_id))
    if pay is None:
        raise NotFound("Unknown order")
    if pay.patient_id != patient_id:
        raise Forbidden("Not your payment")
    if pay.status == PAY_PAID:
        return pay  # idempotent
    expected = checkout_signature(order_id, provider_payment_id)
    if not hmac.compare_digest(expected, signature or ""):
        raise BadRequest("Payment signature is invalid")
    _mark_paid(db, pay, provider_payment_id)
    return pay


def _mark_paid(db: Session, pay: Payment, provider_payment_id: str) -> None:
    pay.status = PAY_PAID
    pay.provider_payment_id = provider_payment_id
    events.record(db, pay.appointment_id, events.PAID, pay.patient_id, amount=pay.amount)
    db.commit()


def handle_webhook(db: Session, raw_body: bytes, signature: str | None) -> dict:
    """Razorpay-style webhook: HMAC over the raw body with the webhook secret."""
    import json

    secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not secret or not signature or not hmac.compare_digest(_hmac(secret, raw_body), signature):
        raise BadRequest("Invalid webhook signature")
    event = json.loads(raw_body or b"{}")
    if event.get("event") != "payment.captured":
        return {"ignored": event.get("event")}
    entity = event["payload"]["payment"]["entity"]
    pay = db.scalar(select(Payment).where(Payment.provider_order_id == entity.get("order_id")))
    if pay is None:
        return {"ignored": "unknown order"}
    if pay.status != PAY_PAID:
        _mark_paid(db, pay, entity.get("id", ""))
    return {"ok": True}


# --------------------------------------------------------------------------
# Refunds
# --------------------------------------------------------------------------
def refund_for_cancellation(db: Session, appt: Appointment) -> bool:
    """Refund a paid appointment if policy allows. Returns True if refunded."""
    pay = db.scalar(
        select(Payment).where(Payment.appointment_id == appt.id, Payment.status == PAY_PAID)
    )
    if pay is None:
        return False
    clinic_fault = appt.cancelled_by in ("clinic", "admin")
    if not clinic_fault and appt.late_cancel:
        return False
    if pay.provider == "razorpay" and pay.provider_payment_id:
        try:
            _razorpay_refund(pay.provider_payment_id, pay.amount)
        except Exception as exc:  # noqa: BLE001
            logger.error("razorpay refund failed for payment %s: %s", pay.id, exc)
            return False  # stays PAID so an operator can retry; never mark refunded blindly
    pay.status = PAY_REFUNDED
    db.commit()
    return True


# --------------------------------------------------------------------------
# Razorpay REST (no SDK)
# --------------------------------------------------------------------------
def _razorpay_create_order(amount: int, receipt: str) -> str:
    import httpx

    r = httpx.post(
        "https://api.razorpay.com/v1/orders",
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
        json={"amount": amount, "currency": "INR", "receipt": receipt},
        timeout=15,
    )
    if r.status_code >= 400:
        raise BadRequest("Could not start the payment; please try again")
    return r.json()["id"]


def _razorpay_refund(payment_id: str, amount: int) -> None:
    import httpx

    r = httpx.post(
        f"https://api.razorpay.com/v1/payments/{payment_id}/refund",
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
        json={"amount": amount},
        timeout=15,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"refund failed: {r.status_code} {r.text[:200]}")
