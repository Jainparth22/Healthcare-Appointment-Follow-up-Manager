"""Notifications for the workflow features (waitlist, follow-ups, alternatives
after a doctor's leave, medication/appointment reminders on the patient's
preferred channel). Same contract as ``notifications``: best effort, enqueue
through the durable outbox, dedupe-keyed.
"""
from __future__ import annotations

import datetime as dt
import logging

from ..config import settings
from ..models import Appointment, FollowUp, User
from .email import enqueue_email
from . import quicklinks
from .notifications import _clinic, _doctor_email, _doctor_name, _fmt

logger = logging.getLogger(__name__)


def send_extra_channel(
    user: User,
    *,
    subject: str,
    text: str,
    kind: str,
    dedupe_key: str,
    related_appointment_id: int | None = None,
) -> None:
    """SMS / WhatsApp copy, only when the patient chose it and has a phone."""
    channel = getattr(user, "notify_channel", "email") or "email"
    if channel in ("sms", "whatsapp") and user.phone:
        enqueue_email(
            to_email=user.phone, subject=subject, text=text, kind=kind, channel=channel,
            dedupe_key=f"{dedupe_key}:{channel}", related_appointment_id=related_appointment_id,
        )


def send_to_user(
    user: User,
    *,
    subject: str,
    text: str,
    kind: str,
    dedupe_key: str,
    related_appointment_id: int | None = None,
) -> None:
    """Email always; plus the patient's preferred SMS/WhatsApp channel."""
    enqueue_email(
        to_email=user.email, subject=subject, text=text, kind=kind,
        dedupe_key=dedupe_key, related_appointment_id=related_appointment_id,
    )
    send_extra_channel(
        user, subject=subject, text=text, kind=kind, dedupe_key=dedupe_key,
        related_appointment_id=related_appointment_id,
    )


def notify_waitlist_offer(appt: Appointment) -> None:
    send_to_user(
        appt.patient,
        subject="A slot just opened up - confirm it now",
        text=(
            f"Hi {appt.patient.full_name},\n\n"
            f"A slot with Dr. {_doctor_name(appt)} on {_fmt(appt.scheduled_start)} has become available "
            f"and we are holding it for you for {settings.HOLD_MINUTES} minutes.\n"
            f"Open {settings.BASE_URL}/patient/appointments to confirm it before it is offered to the next person.\n\n"
            f"- {_clinic()}"
        ),
        kind="waitlist_offer",
        dedupe_key=f"appt:{appt.id}:waitlist_offer",
        related_appointment_id=appt.id,
    )


def notify_followup_reminder(fu: FollowUp, patient: User, doctor_name: str, stage: int) -> None:
    due = fu.due_date.strftime("%d %b %Y")
    if stage == 0:
        lead = f"Dr. {doctor_name} asked you to come back for a follow-up around {due}."
    elif stage == 1:
        lead = f"Your follow-up with Dr. {doctor_name} is due today ({due})."
    else:
        lead = f"Your follow-up with Dr. {doctor_name} (due {due}) has not been booked yet."
    reason = f"\nReason: {fu.reason}" if fu.reason else ""
    send_to_user(
        patient,
        subject="Follow-up reminder",
        text=(
            f"Hi {patient.full_name},\n\n{lead}{reason}\n\n"
            f"Book it here: {settings.BASE_URL}/patient/book/{fu.doctor_id}?follow_up={fu.id}\n\n- {_clinic()}"
        ),
        kind="followup_reminder",
        dedupe_key=f"followup:{fu.id}:stage:{stage}",
    )


def notify_followup_escalation(fu: FollowUp, patient: User, appt: Appointment) -> None:
    email = _doctor_email(appt)
    if not email:
        return
    enqueue_email(
        to_email=email,
        subject=f"Follow-up not booked: {patient.full_name}",
        text=(
            f"Hi Dr. {_doctor_name(appt)},\n\n{patient.full_name} has not booked the follow-up that was due "
            f"on {fu.due_date.strftime('%d %b %Y')} despite {fu.reminders_sent} reminders. You may want to contact them.\n\n"
            f"- {_clinic()}"
        ),
        kind="followup_escalation",
        dedupe_key=f"followup:{fu.id}:escalated",
        related_appointment_id=appt.id,
    )


def alternatives_text(alternatives: list[dict]) -> str:
    if not alternatives:
        return ""
    lines = ["", "Nearest available slots:"]
    for a in alternatives:
        when = a["start_time"].astimezone(_tz()).strftime("%a %d %b, %I:%M %p")
        lines.append(f"  - Dr. {a['doctor_name']} ({a['specialisation']}): {when}")
    lines.append(f"Book here: {settings.BASE_URL}/patient/doctors")
    return "\n".join(lines)


def _tz():
    from zoneinfo import ZoneInfo

    return ZoneInfo(settings.CLINIC_TZ)


def notify_medication_reminder_user(user: User, *, medication: str, dosage: str | None, reminder_id: int) -> None:
    dose = f" ({dosage})" if dosage else ""
    send_to_user(
        user,
        subject=f"Medication reminder: {medication}",
        text=(
            f"Hi {user.full_name},\n\nIt is time to take {medication}{dose}.\n"
            f"Tap once to record it as taken: {quicklinks.ack_url(reminder_id)}\n\n- {_clinic()}"
        ),
        kind="medication_reminder",
        dedupe_key=f"medrem:{reminder_id}",
    )


def notify_appointment_reminder_extra(appt: Appointment) -> None:
    """The SMS/WhatsApp copy of the appointment reminder (email is sent by
    ``notifications.notify_appointment_reminder``)."""
    key_time = (appt.scheduled_start or dt.datetime.now(dt.timezone.utc)).isoformat()
    extra = f"\nJoin the video visit: {appt.meeting_url}" if appt.meeting_url else ""
    send_extra_channel(
        appt.patient,
        subject="Appointment reminder",
        text=(
            f"Hi {appt.patient.full_name},\n\nReminder: your appointment with Dr. {_doctor_name(appt)} "
            f"is on {_fmt(appt.scheduled_start)}.{extra}\n\nReply or cancel from your portal if your plans change.\n\n- {_clinic()}"
        ),
        kind="appointment_reminder",
        dedupe_key=f"appt:{appt.id}:reminder:{key_time}:user",
        related_appointment_id=appt.id,
    )
