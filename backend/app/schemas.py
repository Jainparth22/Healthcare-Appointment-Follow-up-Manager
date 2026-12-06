"""Pydantic request/response schemas."""
from __future__ import annotations

import datetime as dt
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import ROLE_PATIENT, ROLES
from .validators import Email

# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
class RegisterIn(BaseModel):
    email: Email
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=40)
    role: str = ROLE_PATIENT  # only patient self-registration is honoured server-side

    @field_validator("role")
    @classmethod
    def _valid_role(cls, v: str) -> str:
        return v if v in ROLES else ROLE_PATIENT


class LoginIn(BaseModel):
    email: Email
    password: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    # Deliberately a plain `str`, not a validated Email: this is an OUTPUT model.
    # Re-validating an address already persisted in the database turns a data
    # problem into a 500 for the whole endpoint (that is exactly what happened
    # to GET /api/auth/me for every `@clinic.test` demo account). Validation
    # belongs on the way IN.
    email: str
    full_name: str
    role: str
    phone: Optional[str] = None


# --------------------------------------------------------------------------
# Doctors / admin
# --------------------------------------------------------------------------
class WorkingHourIn(BaseModel):
    day_of_week: int = Field(ge=0, le=6)
    start_time: dt.time
    end_time: dt.time

    @field_validator("end_time")
    @classmethod
    def _end_after_start(cls, v: dt.time, info):
        start = info.data.get("start_time")
        if start is not None and v <= start:
            raise ValueError("end_time must be after start_time")
        return v


class DoctorCreateIn(BaseModel):
    email: Email
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=200)
    specialisation: str = Field(min_length=1, max_length=120)
    bio: Optional[str] = None
    slot_duration_min: int = Field(default=30, ge=5, le=240)
    phone: Optional[str] = Field(default=None, max_length=40)
    consultation_fee: int = Field(default=0, ge=0, le=10_000_000, description="minor units (paise)")
    teleconsult_enabled: bool = False
    registration_no: Optional[str] = Field(default=None, max_length=60)
    qualifications: Optional[str] = Field(default=None, max_length=200)
    working_hours: list[WorkingHourIn] = Field(default_factory=list)


class DoctorUpdateIn(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=200)
    specialisation: Optional[str] = Field(default=None, max_length=120)
    bio: Optional[str] = None
    slot_duration_min: Optional[int] = Field(default=None, ge=5, le=240)
    consultation_fee: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    teleconsult_enabled: Optional[bool] = None
    registration_no: Optional[str] = Field(default=None, max_length=60)
    qualifications: Optional[str] = Field(default=None, max_length=200)
    active: Optional[bool] = None


class DoctorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    full_name: str
    specialisation: str
    bio: Optional[str] = None
    slot_duration_min: int
    active: bool
    consultation_fee: int = 0
    teleconsult_enabled: bool = False
    registration_no: Optional[str] = None
    qualifications: Optional[str] = None


class LeaveIn(BaseModel):
    leave_date: dt.date
    reason: Optional[str] = Field(default=None, max_length=255)


class SlotOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    doctor_id: int
    start_time: dt.datetime
    end_time: dt.datetime
    status: str


# --------------------------------------------------------------------------
# Appointments (patient flow)
# --------------------------------------------------------------------------
class HoldIn(BaseModel):
    slot_id: int
    dependent_id: Optional[int] = None
    visit_type: Literal["in_person", "teleconsult"] = "in_person"
    follow_up_id: Optional[int] = None


class IntakeIn(BaseModel):
    """Optional structured intake that turns a free-text blob into usable context."""
    duration_days: Optional[int] = Field(default=None, ge=0, le=3650)
    severity: Optional[int] = Field(default=None, ge=1, le=10)
    current_medications: Optional[str] = Field(default=None, max_length=500)
    allergies: Optional[str] = Field(default=None, max_length=500)
    pregnant: Optional[bool] = None
    worsening: Optional[bool] = None


class SymptomsIn(BaseModel):
    symptoms: str = Field(min_length=1, max_length=4000)
    intake: Optional[IntakeIn] = None


class AppointmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    slot_id: Optional[int] = None
    doctor_id: int
    patient_id: int
    status: str
    symptoms: Optional[str] = None
    scheduled_start: Optional[dt.datetime] = None
    created_at: dt.datetime


class RescheduleIn(BaseModel):
    new_slot_id: int


# --------------------------------------------------------------------------
# LLM structured outputs
# --------------------------------------------------------------------------
UrgencyLevel = Literal["Low", "Medium", "High"]


AI_DISCLAIMER = (
    "AI-generated from the information provided. It is not a diagnosis or medical "
    "advice. In an emergency call your local emergency number immediately."
)


class PreVisitSummary(BaseModel):
    """Structured pre-visit summary — the LLM is constrained to this shape.

    ``urgency_level`` is always the *reconciled* value (max of the LLM's opinion
    and the deterministic red-flag rules); the fields after the three spec
    fields are additive/optional so older stored rows still validate.
    """
    urgency_level: UrgencyLevel
    chief_complaint: str
    suggested_questions: list[str] = Field(min_length=1)
    red_flags: list[str] = Field(default_factory=list)
    urgency_reason: Optional[str] = None
    escalated: bool = False  # True when the rules raised the LLM's urgency

    @field_validator("suggested_questions")
    @classmethod
    def _cap_questions(cls, v: list[str]) -> list[str]:
        # Spec asks for three; be lenient on input but normalise to three.
        cleaned = [q.strip() for q in v if q and q.strip()]
        if not cleaned:
            cleaned = ["What should I expect during this visit?"]
        return cleaned[:3]


class PostVisitDraft(BaseModel):
    """What the LLM is allowed to write. Medications are deliberately absent:
    the schedule is rendered from the doctor's structured prescriptions."""
    summary_text: str
    follow_up_steps: list[str] = Field(default_factory=list)
    warning_signs: list[str] = Field(default_factory=list)


class PostVisitSummary(BaseModel):
    summary_text: str
    medication_schedule: list[str] = Field(default_factory=list)
    follow_up_steps: list[str] = Field(default_factory=list)
    warning_signs: list[str] = Field(default_factory=list)
    disclaimer: str = AI_DISCLAIMER
    validation_issues: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Visits (doctor flow)
# --------------------------------------------------------------------------
class PrescriptionIn(BaseModel):
    medication_name: str = Field(min_length=1, max_length=200)
    dosage: Optional[str] = Field(default=None, max_length=120)
    frequency: Optional[str] = Field(default=None, max_length=120)
    duration_days: int = Field(default=1, ge=1, le=365)
    instructions: Optional[str] = None


class DiagnosisIn(BaseModel):
    code: str = Field(min_length=3, max_length=10)
    title: Optional[str] = Field(default=None, max_length=255)
    primary: bool = False


class CompleteVisitIn(BaseModel):
    doctor_notes: str = Field(min_length=1, max_length=8000)
    prescriptions: list[PrescriptionIn] = Field(default_factory=list)
    diagnoses: list[DiagnosisIn] = Field(default_factory=list, max_length=10)
    # Ask for a follow-up visit N days from today (tracked + reminded until booked).
    follow_up_days: Optional[int] = Field(default=None, ge=1, le=365)
    follow_up_reason: Optional[str] = Field(default=None, max_length=255)
    # The prescribing safety check can block (allergy / dangerous interaction). The
    # doctor may override, but must say why; the override is audited.
    acknowledge_warnings: bool = False
    override_reason: Optional[str] = Field(default=None, max_length=500)


class PrescriptionCheckIn(BaseModel):
    prescriptions: list[PrescriptionIn] = Field(default_factory=list)


class SummaryEditIn(BaseModel):
    """Doctor edits applied when approving an AI draft (all optional)."""
    summary_text: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    follow_up_steps: Optional[list[str]] = None
    warning_signs: Optional[list[str]] = None


class AmendNotesIn(BaseModel):
    doctor_notes: str = Field(min_length=1, max_length=8000)


# --------------------------------------------------------------------------
# Profile / dependents / waitlist
# --------------------------------------------------------------------------
class ProfileIn(BaseModel):
    date_of_birth: Optional[dt.date] = None
    sex: Optional[str] = Field(default=None, max_length=20)
    blood_group: Optional[str] = Field(default=None, max_length=5)
    allergies: Optional[str] = Field(default=None, max_length=1000)
    conditions: Optional[str] = Field(default=None, max_length=1000)
    current_medications: Optional[str] = Field(default=None, max_length=1000)
    emergency_contact_name: Optional[str] = Field(default=None, max_length=200)
    emergency_contact_phone: Optional[str] = Field(default=None, max_length=40)
    # account-level preferences
    phone: Optional[str] = Field(default=None, max_length=40)
    language: Optional[Literal["en", "hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa"]] = None
    notify_channel: Optional[Literal["email", "sms", "whatsapp"]] = None
    ai_consent: Optional[bool] = None
    share_history: Optional[bool] = None
    # your own daily routine for medicine reminders, HH:MM per part of the day
    dose_prefs: Optional[dict[Literal["morning", "afternoon", "evening", "night"], str]] = None

    @field_validator("dose_prefs")
    @classmethod
    def _valid_times(cls, v):
        import re as _re

        for k, t in (v or {}).items():
            if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t or ""):
                raise ValueError(f"{k}: use HH:MM (24-hour)")
        return v


class DeleteAccountIn(BaseModel):
    password: str
    confirm: Literal["DELETE"]


class DependentIn(BaseModel):
    full_name: str = Field(min_length=1, max_length=200)
    relation: str = Field(default="other", max_length=40)
    date_of_birth: Optional[dt.date] = None
    sex: Optional[str] = Field(default=None, max_length=20)
    allergies: Optional[str] = Field(default=None, max_length=1000)
    conditions: Optional[str] = Field(default=None, max_length=1000)


class WaitlistIn(BaseModel):
    doctor_id: int
    date_from: dt.date
    date_to: dt.date


# --------------------------------------------------------------------------
# Generic
# --------------------------------------------------------------------------
class Message(BaseModel):
    detail: str
