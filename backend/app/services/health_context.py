"""Assemble clinical context about the person a visit is FOR (the account holder
or one of their dependents) - used by the pre-visit LLM prompt (minimised) and by
the doctor's brief (full)."""
from __future__ import annotations

import datetime as dt
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    APPT_COMPLETED,
    Appointment,
    Dependent,
    PatientProfile,
    Prescription,
    User,
)


def _age(dob: dt.date | None) -> int | None:
    if dob is None:
        return None
    today = dt.date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def subject_context(db: Session, appt: Appointment) -> dict:
    """Facts about the patient the appointment is for."""
    if appt.dependent_id:
        dep = db.get(Dependent, appt.dependent_id)
        if dep is not None:
            return {
                "name": dep.full_name, "relation": dep.relation, "age": _age(dep.date_of_birth),
                "sex": dep.sex, "allergies": dep.allergies, "conditions": dep.conditions,
                "current_medications": None, "no_show_count": 0, "is_dependent": True,
            }
    prof = db.scalar(select(PatientProfile).where(PatientProfile.user_id == appt.patient_id))
    user = db.get(User, appt.patient_id)
    return {
        "name": user.full_name if user else None, "relation": "self",
        "age": _age(prof.date_of_birth) if prof else None, "sex": prof.sex if prof else None,
        "blood_group": prof.blood_group if prof else None,
        "allergies": prof.allergies if prof else None, "conditions": prof.conditions if prof else None,
        "current_medications": prof.current_medications if prof else None,
        "no_show_count": prof.no_show_count if prof else 0, "is_dependent": False,
    }


def ai_consent(db: Session, patient_id: int) -> bool:
    """May this patient's text be sent to the external LLM?"""
    from ..config import settings

    if not settings.REQUIRE_AI_CONSENT:
        return True
    prof = db.scalar(select(PatientProfile).where(PatientProfile.user_id == patient_id))
    return bool(prof and prof.ai_consent)


def intake_text(appt: Appointment) -> str:
    """Render the structured intake as plain facts the model (and doctor) can use."""
    if not appt.intake_json:
        return ""
    try:
        d = json.loads(appt.intake_json)
    except ValueError:
        return ""
    parts = []
    if d.get("duration_days") is not None:
        parts.append(f"duration: {d['duration_days']} day(s)")
    if d.get("severity") is not None:
        parts.append(f"severity: {d['severity']}/10")
    if d.get("worsening") is not None:
        parts.append("getting worse" if d["worsening"] else "not getting worse")
    if d.get("pregnant"):
        parts.append("pregnant")
    if d.get("current_medications"):
        parts.append(f"takes: {d['current_medications']}")
    if d.get("allergies"):
        parts.append(f"allergies: {d['allergies']}")
    return "; ".join(parts)


def llm_profile_text(db: Session, appt: Appointment) -> str:
    """Minimised context for the model: no name, no contact details."""
    c = subject_context(db, appt)
    bits = []
    if c.get("age") is not None:
        bits.append(f"age {c['age']}")
    if c.get("sex"):
        bits.append(c["sex"])
    if c.get("allergies"):
        bits.append(f"allergies: {c['allergies']}")
    if c.get("conditions"):
        bits.append(f"conditions: {c['conditions']}")
    if c.get("current_medications"):
        bits.append(f"current medications: {c['current_medications']}")
    extra = intake_text(appt)
    if extra:
        bits.append(extra)
    return "; ".join(bits)


def history(db: Session, appt: Appointment, limit: int = 5) -> list[dict]:
    """Previous completed visits for the same person (doctor-facing)."""
    q = select(Appointment).where(
        Appointment.patient_id == appt.patient_id,
        Appointment.status == APPT_COMPLETED,
        Appointment.id != appt.id,
    )
    q = q.where(Appointment.dependent_id == appt.dependent_id) if appt.dependent_id else q.where(
        Appointment.dependent_id.is_(None)
    )
    prof = db.scalar(select(PatientProfile).where(PatientProfile.user_id == appt.patient_id))
    if prof is not None and not prof.share_history:
        q = q.where(Appointment.doctor_id == appt.doctor_id)  # patient limited history to the treating doctor
    rows = db.scalars(q.order_by(Appointment.scheduled_start.desc()).limit(limit)).all()
    out = []
    for a in rows:
        meds = db.scalars(select(Prescription).where(Prescription.appointment_id == a.id)).all()
        out.append(
            {
                "appointment_id": a.id,
                "date": a.scheduled_start.isoformat() if a.scheduled_start else None,
                "doctor": a.doctor.user.full_name if a.doctor else None,
                "notes": (a.doctor_notes or "")[:500],
                "medications": [f"{m.medication_name} {m.dosage or ''}".strip() for m in meds],
                "diagnoses": __import__("app.services.coding", fromlist=["x"]).for_appointment(db, a.id),
            }
        )
    return out
