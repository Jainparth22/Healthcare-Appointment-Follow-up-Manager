"""Reminder dispatch tasks (periodic).

* ``reminders.medications`` — sends due medication reminders and marks them
  ``sent``. Enqueue-then-mark ordering + the ``medrem:{id}`` dedupe key make it
  at-least-once with no duplicate emails.
* ``reminders.appointments`` — sends a reminder for every confirmed appointment
  starting within the next window. Idempotent via the outbox dedupe key, so
  re-running the sweep doesn't re-notify.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from ..celery_app import celery_app
from ..database import SessionLocal, utcnow
from ..models import (
    APPT_CONFIRMED,
    REMINDER_FAILED,
    REMINDER_PENDING,
    REMINDER_SENT,
    Appointment,
    MedicationReminder,
    Prescription,
    User,
)
from ..services import followups, reminders as reminder_service
from ..services.notifications import notify_appointment_reminder
from ..services.notify_flow import notify_appointment_reminder_extra, notify_medication_reminder_user

APPT_REMINDER_WINDOW_HOURS = 24


@celery_app.task(name="reminders.medications")
def dispatch_medication_reminders_task(limit: int = 200) -> int:
    db = SessionLocal()
    try:
        now = utcnow()
        rows = db.scalars(
            select(MedicationReminder)
            .where(MedicationReminder.status == REMINDER_PENDING, MedicationReminder.scheduled_at <= now)
            .order_by(MedicationReminder.scheduled_at)
            .limit(limit)
        ).all()
        sent = 0
        for r in rows:
            presc = db.get(Prescription, r.prescription_id)
            patient = db.get(User, r.patient_id)
            if presc is None or patient is None:
                r.status = REMINDER_FAILED
                continue
            notify_medication_reminder_user(
                patient, medication=presc.medication_name, dosage=presc.dosage, reminder_id=r.id
            )
            r.status = REMINDER_SENT
            r.sent_at = now
            sent += 1
        db.commit()
        return sent
    finally:
        db.close()


@celery_app.task(name="reminders.appointments")
def dispatch_appointment_reminders_task() -> int:
    db = SessionLocal()
    try:
        now = utcnow()
        horizon = now + dt.timedelta(hours=APPT_REMINDER_WINDOW_HOURS)
        appts = db.scalars(
            select(Appointment).where(
                Appointment.status == APPT_CONFIRMED,
                Appointment.scheduled_start > now,
                Appointment.scheduled_start <= horizon,
            )
        ).all()
        for appt in appts:
            notify_appointment_reminder(appt)
            notify_appointment_reminder_extra(appt)
        return len(appts)
    finally:
        db.close()


@celery_app.task(name="reminders.extend")
def extend_medication_reminders_task() -> int:
    """Daily: materialise the next stretch of reminders for long prescriptions."""
    db = SessionLocal()
    try:
        import datetime as _dt

        today = _dt.date.today()
        rows = db.scalars(select(Prescription)).all()
        created = 0
        for p in rows:
            if p.start_date + _dt.timedelta(days=p.duration_days) > today:
                created += reminder_service.generate_reminders(db, p)
        return created
    finally:
        db.close()


@celery_app.task(name="followups.dispatch")
def dispatch_followups_task() -> int:
    db = SessionLocal()
    try:
        return followups.dispatch_due(db)
    finally:
        db.close()


@celery_app.task(name="summaries.nudge")
def nudge_pending_approvals_task() -> int:
    """Hourly: tell a doctor about AI drafts that have waited for approval too long.

    A patient cannot see their visit summary until the doctor approves it, so a
    forgotten draft is a real service failure. One message per doctor per day."""
    import datetime as _dt

    from ..config import settings
    from ..models import DoctorProfile, Summary
    from ..services.email import enqueue_email

    db = SessionLocal()
    try:
        cutoff = utcnow() - _dt.timedelta(hours=settings.SUMMARY_NUDGE_HOURS)
        rows = db.scalars(
            select(Summary).where(Summary.kind == "postvisit", Summary.approval_status == "pending",
                                  Summary.created_at <= cutoff)
        ).all()
        per_doctor: dict[int, int] = {}
        for s in rows:
            appt = db.get(Appointment, s.appointment_id)
            if appt is not None:
                per_doctor[appt.doctor_id] = per_doctor.get(appt.doctor_id, 0) + 1
        sent = 0
        today = utcnow().date().isoformat()
        for doctor_id, n in per_doctor.items():
            doc = db.get(DoctorProfile, doctor_id)
            if doc is None:
                continue
            enqueue_email(
                to_email=doc.user.email,
                subject=f"{n} visit summar{'y' if n == 1 else 'ies'} waiting for your approval",
                text=(f"Hi Dr. {doc.user.full_name},\n\n{n} patient summar{'y is' if n == 1 else 'ies are'} waiting for your review "
                      f"and are not visible to patients yet.\nOpen {settings.BASE_URL}/doctor#approvals\n\n- {settings.EMAIL_FROM_NAME}"),
                kind="approval_nudge",
                dedupe_key=f"nudge:{doctor_id}:{today}",
            )
            sent += 1
        return sent
    finally:
        db.close()
