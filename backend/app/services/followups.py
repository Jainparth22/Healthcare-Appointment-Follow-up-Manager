"""Follow-up loop: the doctor asks for a follow-up -> we track it -> remind the
patient on a schedule -> escalate to the doctor if it is never booked.

Reminder stages (days relative to ``due_date``): -2 heads-up, 0 due today,
+3 and +7 overdue. After the last stage the doctor is told once.
"""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import utcnow
from ..models import (
    FU_BOOKED,
    FU_DONE,
    FU_PENDING,
    Appointment,
    FollowUp,
    User,
)
from . import notify_flow

logger = logging.getLogger(__name__)

STAGE_OFFSETS = (-2, 0, 3, 7)


def create(db: Session, appt: Appointment, days: int, reason: str | None) -> FollowUp:
    """Create (in the caller's transaction) a follow-up ``days`` after today."""
    today = dt.datetime.now(ZoneInfo(settings.CLINIC_TZ)).date()
    fu = FollowUp(
        origin_appointment_id=appt.id,
        patient_id=appt.patient_id,
        doctor_id=appt.doctor_id,
        due_date=today + dt.timedelta(days=days),
        reason=(reason or "")[:255] or None,
    )
    db.add(fu)
    db.flush()
    return fu


def mark_done_for_appointment(db: Session, appt: Appointment) -> None:
    """Completing a visit that was booked as a follow-up closes that follow-up."""
    if appt.follow_up_id is None:
        return
    fu = db.get(FollowUp, appt.follow_up_id)
    if fu is not None and fu.status == FU_BOOKED:
        fu.status = FU_DONE


def to_dict(fu: FollowUp, doctor_name: str | None = None) -> dict:
    return {
        "id": fu.id,
        "doctor_id": fu.doctor_id,
        "doctor_name": doctor_name,
        "due_date": fu.due_date.isoformat(),
        "reason": fu.reason,
        "status": fu.status,
        "booked_appointment_id": fu.booked_appointment_id,
        "overdue": fu.status == FU_PENDING and fu.due_date < dt.date.today(),
    }


def dispatch_due(db: Session, today: dt.date | None = None) -> int:
    """Send every follow-up reminder that has come due. Idempotent (outbox dedupe
    keys + ``reminders_sent`` cursor), so the task can run as often as we like."""
    today = today or dt.datetime.now(ZoneInfo(settings.CLINIC_TZ)).date()
    sent = 0
    pending = db.scalars(select(FollowUp).where(FollowUp.status == FU_PENDING)).all()
    for fu in pending:
        while fu.reminders_sent < len(STAGE_OFFSETS) and today >= fu.due_date + dt.timedelta(
            days=STAGE_OFFSETS[fu.reminders_sent]
        ):
            patient = db.get(User, fu.patient_id)
            origin = db.get(Appointment, fu.origin_appointment_id)
            if patient is None or origin is None:
                break
            notify_flow.notify_followup_reminder(fu, patient, origin.doctor.user.full_name, fu.reminders_sent)
            fu.reminders_sent += 1
            fu.last_reminded_at = utcnow()
            sent += 1
            break  # one stage per run: a long outage must not burst-send all four
        if fu.reminders_sent >= len(STAGE_OFFSETS) and not fu.escalated_to_doctor:
            patient = db.get(User, fu.patient_id)
            origin = db.get(Appointment, fu.origin_appointment_id)
            if patient is not None and origin is not None:
                notify_flow.notify_followup_escalation(fu, patient, origin)
                fu.escalated_to_doctor = True
    db.commit()
    return sent
