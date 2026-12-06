"""SQLAlchemy models.

Design highlight — the **slots / appointments split**:

* ``slots`` is the *inventory & concurrency* layer. A slot is the unit of the
  compare-and-swap (CAS) that prevents double-booking. Racing, holds, expiry
  and blocking all happen here.
* ``appointments`` is the *clinical record* layer (symptoms, notes, calendar
  event ids). It points at exactly one slot.

All enums are plain strings (portable across SQLite/Postgres). All timestamps
use :class:`UTCDateTime` (tz-aware UTC on both engines).
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    Boolean,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base, UTCDateTime, utcnow

# --------------------------------------------------------------------------
# Enum-like string constants (kept as plain strings for DB portability)
# --------------------------------------------------------------------------
ROLE_PATIENT = "patient"
ROLE_DOCTOR = "doctor"
ROLE_ADMIN = "admin"
ROLES = (ROLE_PATIENT, ROLE_DOCTOR, ROLE_ADMIN, "staff")

SLOT_FREE = "free"
SLOT_HELD = "held"
SLOT_BOOKED = "booked"
SLOT_BLOCKED = "blocked"

APPT_HOLDING = "holding"
APPT_CONFIRMED = "confirmed"
APPT_COMPLETED = "completed"
APPT_CANCELLED = "cancelled"
APPT_EXPIRED = "expired"
APPT_NO_SHOW = "no_show"
ROLE_STAFF = "staff"

SUMMARY_PREVISIT = "previsit"
SUMMARY_POSTVISIT = "postvisit"
SUMMARY_OK = "ok"
SUMMARY_FALLBACK = "fallback"
SUMMARY_ERROR = "error"

APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"

OUTBOX_PENDING = "pending"
OUTBOX_SENDING = "sending"
OUTBOX_SENT = "sent"
OUTBOX_FAILED = "failed"
OUTBOX_DEAD = "dead"

REMINDER_PENDING = "pending"
REMINDER_SENT = "sent"
REMINDER_FAILED = "failed"


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default=ROLE_PATIENT)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Session control: bump token_version to revoke every issued JWT at once.
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    language: Mapped[str] = mapped_column(String(10), nullable=False, default="en")
    notify_channel: Mapped[str] = mapped_column(String(12), nullable=False, default="email")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    doctor_profile: Mapped["DoctorProfile | None"] = relationship(
        back_populates="user", uselist=False, cascade="all, delete-orphan"
    )


# --------------------------------------------------------------------------
# Doctor configuration
# --------------------------------------------------------------------------
class DoctorProfile(Base):
    __tablename__ = "doctor_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    specialisation: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    slot_duration_min: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Printed on every prescription (a legal requirement for a valid Rx in India: NMC/state registration).
    registration_no: Mapped[str | None] = mapped_column(String(60), nullable=True)
    qualifications: Mapped[str | None] = mapped_column(String(200), nullable=True)
    consultation_fee: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # minor units
    teleconsult_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    user: Mapped[User] = relationship(back_populates="doctor_profile")
    working_hours: Mapped[list["DoctorWorkingHours"]] = relationship(
        back_populates="doctor", cascade="all, delete-orphan"
    )
    leaves: Mapped[list["DoctorLeave"]] = relationship(
        back_populates="doctor", cascade="all, delete-orphan"
    )


class DoctorWorkingHours(Base):
    __tablename__ = "doctor_working_hours"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(
        ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    day_of_week: Mapped[int] = mapped_column(Integer, nullable=False)  # 0=Mon .. 6=Sun
    start_time: Mapped[dt.time] = mapped_column(Time, nullable=False)
    end_time: Mapped[dt.time] = mapped_column(Time, nullable=False)

    doctor: Mapped[DoctorProfile] = relationship(back_populates="working_hours")

    __table_args__ = (
        UniqueConstraint("doctor_id", "day_of_week", "start_time", name="uq_wh_doctor_day_start"),
    )


class DoctorLeave(Base):
    __tablename__ = "doctor_leaves"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(
        ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    leave_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    doctor: Mapped[DoctorProfile] = relationship(back_populates="leaves")

    __table_args__ = (
        UniqueConstraint("doctor_id", "leave_date", name="uq_leave_doctor_date"),
    )


# --------------------------------------------------------------------------
# Slots — the inventory / concurrency layer (unit of CAS)
# --------------------------------------------------------------------------
class Slot(Base):
    __tablename__ = "slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(
        ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False
    )
    start_time: Mapped[dt.datetime] = mapped_column(UTCDateTime, nullable=False)
    end_time: Mapped[dt.datetime] = mapped_column(UTCDateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=SLOT_FREE)

    # Hold bookkeeping
    held_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    hold_expires_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    appointment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Optimistic-concurrency version counter (bumped on every state transition).
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    __table_args__ = (
        # L3 integrity net + makes slot generation idempotent.
        UniqueConstraint("doctor_id", "start_time", name="uq_slot_doctor_start"),
        Index("ix_slot_doctor_start", "doctor_id", "start_time"),
        Index("ix_slot_status_expiry", "status", "hold_expires_at"),
    )


# --------------------------------------------------------------------------
# Appointments — the clinical record layer
# --------------------------------------------------------------------------
class Appointment(Base):
    __tablename__ = "appointments"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Nullable + unique: an appointment "occupies" a slot while active. On
    # cancel/expire we detach (slot_id -> NULL) so the slot can be recycled and
    # re-booked by a fresh appointment. UNIQUE permits many NULLs on both
    # SQLite and Postgres, so it still enforces "one active appointment / slot".
    slot_id: Mapped[int | None] = mapped_column(
        ForeignKey("slots.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    doctor_id: Mapped[int] = mapped_column(
        ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=APPT_HOLDING)

    # Snapshot of the booked time so history survives slot detachment.
    scheduled_start: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    scheduled_end: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)

    # Who the visit is for (NULL = the account holder) and what kind of visit.
    dependent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    visit_type: Mapped[str] = mapped_column(String(16), nullable=False, default="in_person")
    meeting_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    intake_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_in_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(12), nullable=True)  # patient|admin|clinic
    late_cancel: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    follow_up_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    booked_by_staff_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # walk-in / phone booking

    symptoms: Mapped[str | None] = mapped_column(Text, nullable=True)
    doctor_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    google_event_id_patient: Mapped[str | None] = mapped_column(String(255), nullable=True)
    google_event_id_doctor: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    slot: Mapped[Slot] = relationship()
    doctor: Mapped[DoctorProfile] = relationship()
    patient: Mapped[User] = relationship()
    summaries: Mapped[list["Summary"]] = relationship(
        back_populates="appointment", cascade="all, delete-orphan"
    )
    prescriptions: Mapped[list["Prescription"]] = relationship(
        back_populates="appointment", cascade="all, delete-orphan"
    )


# --------------------------------------------------------------------------
# LLM outputs (stored in DB per requirement)
# --------------------------------------------------------------------------
class Summary(Base):
    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(12), nullable=False)  # previsit | postvisit
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str | None] = mapped_column(String(80), nullable=True)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    data_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # structured JSON
    status: Mapped[str] = mapped_column(String(12), nullable=False)  # ok | fallback | error
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Doctor-in-the-loop: post-visit drafts are "pending" until a doctor approves
    # (optionally after editing). Pre-visit rows are "approved" (not applicable).
    approval_status: Mapped[str] = mapped_column(String(10), nullable=False, default="approved")
    approved_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    approved_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edited_by_doctor: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Patient-language copy of an approved post-visit summary (English stays authoritative).
    translation_lang: Mapped[str | None] = mapped_column(String(10), nullable=True)
    translation_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # sha256 of the sanitised input; lets us skip regeneration for unchanged text.
    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    appointment: Mapped[Appointment] = relationship(back_populates="summaries")


# --------------------------------------------------------------------------
# Prescriptions & medication reminders
# --------------------------------------------------------------------------
class Prescription(Base):
    __tablename__ = "prescriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    doctor_id: Mapped[int] = mapped_column(
        ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False
    )
    medication_name: Mapped[str] = mapped_column(String(200), nullable=False)
    dosage: Mapped[str | None] = mapped_column(String(120), nullable=True)
    frequency: Mapped[str | None] = mapped_column(String(120), nullable=True)  # raw text
    times_per_day: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    appointment: Mapped[Appointment] = relationship(back_populates="prescriptions")
    reminders: Mapped[list["MedicationReminder"]] = relationship(
        back_populates="prescription", cascade="all, delete-orphan"
    )


class MedicationReminder(Base):
    __tablename__ = "medication_reminders"

    id: Mapped[int] = mapped_column(primary_key=True)
    prescription_id: Mapped[int] = mapped_column(
        ForeignKey("prescriptions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    scheduled_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=REMINDER_PENDING)
    sent_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    acknowledged_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)  # patient tapped "taken"

    prescription: Mapped[Prescription] = relationship(back_populates="reminders")

    __table_args__ = (
        UniqueConstraint("prescription_id", "scheduled_at", name="uq_reminder_presc_time"),
        Index("ix_reminder_status_time", "status", "scheduled_at"),
    )


# --------------------------------------------------------------------------
# Email outbox (at-least-once delivery with dedupe)
# --------------------------------------------------------------------------
class EmailOutbox(Base):
    __tablename__ = "email_outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    to_email: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    # email | sms | whatsapp  (to_email carries the address OR phone number)
    channel: Mapped[str] = mapped_column(String(12), nullable=False, default="email")
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=OUTBOX_PENDING)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    scheduled_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    sent_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    related_appointment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_outbox_status_sched", "status", "scheduled_at"),
    )


# --------------------------------------------------------------------------
# Google OAuth credentials (refresh token Fernet-encrypted at rest)
# --------------------------------------------------------------------------
class GoogleCredential(Base):
    __tablename__ = "google_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    enc_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    enc_refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_uri: Mapped[str | None] = mapped_column(String(255), nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    expiry: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    connected: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


# --------------------------------------------------------------------------
# Patient health profile & dependents
# --------------------------------------------------------------------------
class PatientProfile(Base):
    """Clinical context about a patient. Sent (minimised) to the pre-visit LLM and
    shown to the doctor; makes allergy / condition checks possible."""

    __tablename__ = "patient_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    date_of_birth: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    sex: Mapped[str | None] = mapped_column(String(20), nullable=True)
    blood_group: Mapped[str | None] = mapped_column(String(5), nullable=True)
    allergies: Mapped[str | None] = mapped_column(Text, nullable=True)
    conditions: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_medications: Mapped[str | None] = mapped_column(Text, nullable=True)
    emergency_contact_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    emergency_contact_phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    no_show_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Consent: the symptom text is sent to a third-party LLM only if the patient agreed.
    ai_consent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ai_consent_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # May other doctors (not only the treating one) see this patient's earlier visits?
    share_history: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # {"morning": "08:00", "afternoon": "14:00", "evening": "18:00", "night": "21:00"}
    dose_prefs_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class Dependent(Base):
    """A family member an account holder books for (child, parent...). Messages go
    to the owner; the clinical context belongs to the dependent."""

    __tablename__ = "dependents"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    relation: Mapped[str] = mapped_column(String(40), nullable=False, default="other")
    date_of_birth: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    sex: Mapped[str | None] = mapped_column(String(20), nullable=True)
    allergies: Mapped[str | None] = mapped_column(Text, nullable=True)
    conditions: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)


# --------------------------------------------------------------------------
# Appointment event log (timeline + audit of state transitions)
# --------------------------------------------------------------------------
class AppointmentEvent(Base):
    __tablename__ = "appointment_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    type: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)


class AuditLog(Base):
    """Who accessed / changed which clinical record. Append-only."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    actor_role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    resource: Mapped[str] = mapped_column(String(40), nullable=False)
    resource_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    patient_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)  # e.g. "HOLD_MINUTES: 10 -> 15"
    at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False, index=True)


# --------------------------------------------------------------------------
# Follow-up loop & waitlist
# --------------------------------------------------------------------------
FU_PENDING = "pending"
FU_BOOKED = "booked"
FU_DONE = "done"
FU_CANCELLED = "cancelled"


class FollowUp(Base):
    """A follow-up the doctor asked for. Tracked until the patient books it."""

    __tablename__ = "follow_ups"

    id: Mapped[int] = mapped_column(primary_key=True)
    origin_appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False)
    due_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=FU_PENDING)
    booked_appointment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reminders_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_reminded_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)
    escalated_to_doctor: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    __table_args__ = (Index("ix_followup_status_due", "status", "due_date"),)


WL_WAITING = "waiting"
WL_OFFERED = "offered"
WL_FULFILLED = "fulfilled"
WL_CANCELLED = "cancelled"


class WaitlistEntry(Base):
    __tablename__ = "waitlist"

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    date_from: Mapped[dt.date] = mapped_column(Date, nullable=False)
    date_to: Mapped[dt.date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=WL_WAITING)
    offered_appointment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)


# --------------------------------------------------------------------------
# Documents & payments
# --------------------------------------------------------------------------
class PatientDocument(Base):
    __tablename__ = "patient_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    appointment_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)


PAY_CREATED = "created"
PAY_PAID = "paid"
PAY_FAILED = "failed"
PAY_REFUNDED = "refunded"


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)  # minor units (paise)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=PAY_CREATED)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class DoctorBlock(Base):
    """A partial-day absence (surgery, conference, emergency). Whole days use
    ``DoctorLeave``; this blocks only ``start_time``-``end_time`` (clinic-local)."""

    __tablename__ = "doctor_blocks"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(
        ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    block_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    start_time: Mapped[dt.time] = mapped_column(Time, nullable=False)
    end_time: Mapped[dt.time] = mapped_column(Time, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("doctor_id", "block_date", "start_time", "end_time", name="uq_block_window"),
    )


# --------------------------------------------------------------------------
# Runtime settings (admin-editable operational knobs; never secrets)
# --------------------------------------------------------------------------
class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
    updated_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


# --------------------------------------------------------------------------
# Drug knowledge base (importable; a curated starter set is seeded)
# --------------------------------------------------------------------------
class Drug(Base):
    __tablename__ = "drugs"

    id: Mapped[int] = mapped_column(primary_key=True)
    generic_name: Mapped[str] = mapped_column(String(160), nullable=False)
    # lower-cased, punctuation-free key used for lookups ("amoxicillin + clavulanic acid")
    name_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False, index=True)
    atc_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    classes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")      # ["nsaid", ...]
    forms_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")        # [{"form": "tablet", "strengths": ["500 mg"]}]
    max_daily_mg: Mapped[int | None] = mapped_column(Integer, nullable=True)           # adult ceiling, single-ingredient only
    schedule: Mapped[str | None] = mapped_column(String(8), nullable=True)             # OTC | H | H1 | X (India)
    is_combination: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="curated")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[dt.datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    brands: Mapped[list["DrugBrand"]] = relationship(back_populates="drug", cascade="all, delete-orphan")


class DrugBrand(Base):
    __tablename__ = "drug_brands"

    id: Mapped[int] = mapped_column(primary_key=True)
    drug_id: Mapped[int] = mapped_column(ForeignKey("drugs.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    name_key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)

    drug: Mapped[Drug] = relationship(back_populates="brands")

    __table_args__ = (UniqueConstraint("drug_id", "name_key", name="uq_brand_per_drug"),)


class DrugInteraction(Base):
    """A pair of drugs/classes that should not be combined casually. ``a_key`` and
    ``b_key`` are a generic ``name_key`` or a class label."""

    __tablename__ = "drug_interactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    a_key: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    b_key: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="major")  # contraindicated|major|moderate
    message: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="curated")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (UniqueConstraint("a_key", "b_key", name="uq_interaction_pair"),)


# --------------------------------------------------------------------------
# Clinical coding (ICD-10) and vitals
# --------------------------------------------------------------------------
class IcdCode(Base):
    __tablename__ = "icd_codes"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    chapter: Mapped[str | None] = mapped_column(String(80), nullable=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="curated")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Diagnosis(Base):
    __tablename__ = "diagnoses"

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    recorded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)


class Vitals(Base):
    __tablename__ = "vitals"

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    recorded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False, default="clinic")  # clinic | patient
    recorded_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False, index=True)
    bp_systolic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bp_diastolic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pulse: Mapped[int | None] = mapped_column(Integer, nullable=True)
    temperature_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    spo2: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resp_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    height_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    glucose_mg_dl: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    severity: Mapped[str] = mapped_column(String(10), nullable=False, default="normal")  # normal|abnormal|critical
    flags_json: Mapped[str | None] = mapped_column(Text, nullable=True)
