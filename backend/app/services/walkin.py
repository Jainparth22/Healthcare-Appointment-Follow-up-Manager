"""Front-desk booking on behalf of a patient (walk-in / phone).

The patient may already have an account, may be new with an e-mail (they get an
invitation to set a password), or may have no e-mail at all (a placeholder
``.invalid`` address that never receives mail). A counter payment is recorded so
the doctor's fee is not charged twice online.
"""
from __future__ import annotations

import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import BadRequest, Conflict, NotFound
from ..models import (
    PAY_PAID,
    ROLE_PATIENT,
    Appointment,
    DoctorProfile,
    Payment,
    Slot,
    User,
)
from ..validators import normalise_email
from . import booking, events, payments
from .accounts import create_reset_token, register_user
from .email import enqueue_email


def book_for_patient(
    db: Session,
    staff: User,
    *,
    slot_id: int,
    full_name: str,
    email: str | None,
    phone: str | None,
    symptoms: str | None,
    check_in: bool,
) -> tuple[Appointment, bool]:
    slot = db.get(Slot, slot_id)
    if slot is None:
        raise NotFound("Slot not found")
    if not full_name.strip():
        raise BadRequest("Patient name is required")

    created = False
    user = None
    if email:
        user = db.scalar(select(User).where(User.email == normalise_email(email)))
        if user is not None and user.role != ROLE_PATIENT:
            raise Conflict("That e-mail belongs to a staff account")
    if user is None:
        created = True
        if email:
            user = register_user(
                db, email=email, password=secrets.token_urlsafe(24),  # unknown until they reset it
                full_name=full_name, phone=phone, role=ROLE_PATIENT,
            )
        else:
            # No address at all: a placeholder the real validator would (rightly) refuse for
            # sign-up. It can never log in or receive mail; the desk manages this patient.
            user = User(
                email=f"walkin-{uuid.uuid4().hex[:12]}@walkin.invalid", password_hash="!",
                full_name=full_name.strip(), phone=phone, role=ROLE_PATIENT,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
        if email:
            enqueue_email(
                to_email=user.email,
                subject="Your clinic account",
                text=(
                    f"Hi {user.full_name},\n\nThe front desk booked you an appointment. Set a password to view it, "
                    f"get reminders and your visit summary:\n{settings.BASE_URL}/reset-password?token="
                    f"{create_reset_token(user)}\n\n- {settings.EMAIL_FROM_NAME}"
                ),
                kind="account_invite",
                dedupe_key=f"invite:{user.id}",
            )

    appt = booking.hold_slot(db, user.id, slot_id, allow_started=True)
    if symptoms and symptoms.strip():
        booking.set_symptoms(db, user.id, appt.id, symptoms.strip())

    doctor = db.get(DoctorProfile, appt.doctor_id)
    if payments.payment_required(db, appt) and not payments.is_paid(db, appt.id):
        db.add(Payment(appointment_id=appt.id, patient_id=user.id, amount=doctor.consultation_fee,
                       provider="counter", provider_order_id=f"counter-{appt.id}", status=PAY_PAID))
        db.commit()
    appt = booking.confirm_appointment(db, user.id, appt.id)
    appt.booked_by_staff_id = staff.id
    events.record(db, appt.id, "booked_by_staff", staff.id)
    db.commit()
    if check_in:
        appt = booking.check_in(db, appt.id, staff.id)
    return appt, created
