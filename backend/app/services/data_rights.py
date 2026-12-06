"""Patient data rights: a machine-readable export and account deletion.

Deletion is *anonymisation*, not a hard delete: clinical records (visits,
prescriptions, summaries) must normally be retained for a statutory period, so
they stay but are de-linked from the person; everything that is personal data
the clinic has no duty to keep is erased (documents + files, profile, family
members, waitlist, calendar tokens, queued messages) and the login is closed.
"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    APPT_CONFIRMED,
    APPT_HOLDING,
    Appointment,
    Dependent,
    Diagnosis,
    EmailOutbox,
    FollowUp,
    GoogleCredential,
    PatientDocument,
    PatientProfile,
    Payment,
    Prescription,
    Summary,
    User,
    Vitals,
    WaitlistEntry,
)
from . import booking, events


def _iso(v):
    return v.isoformat() if v is not None else None


def export_patient(db: Session, user: User) -> dict:
    profile = db.scalar(select(PatientProfile).where(PatientProfile.user_id == user.id))
    appts = db.scalars(select(Appointment).where(Appointment.patient_id == user.id).order_by(Appointment.id)).all()
    out_appts = []
    for a in appts:
        summaries = db.scalars(select(Summary).where(Summary.appointment_id == a.id).order_by(Summary.id)).all()
        rx = db.scalars(select(Prescription).where(Prescription.appointment_id == a.id)).all()
        out_appts.append(
            {
                "id": a.id, "status": a.status, "scheduled_start": _iso(a.scheduled_start),
                "doctor": a.doctor.user.full_name if a.doctor else None,
                "visit_type": a.visit_type, "symptoms": a.symptoms,
                "intake": json.loads(a.intake_json) if a.intake_json else None,
                "doctor_notes": a.doctor_notes if a.status == "completed" else None,
                "summaries": [
                    {"kind": s.kind, "approval_status": s.approval_status, "provider": s.provider,
                     "created_at": _iso(s.created_at), "content": json.loads(s.data_json) if s.data_json else None}
                    for s in summaries if s.kind == "previsit" or s.approval_status == "approved"
                ],
                "prescriptions": [
                    {"medication": p.medication_name, "dosage": p.dosage, "frequency": p.frequency,
                     "duration_days": p.duration_days, "instructions": p.instructions}
                    for p in rx
                ],
                "events": events.timeline(db, a.id),
            }
        )
    return {
        "exported_at": _iso(__import__("app.database", fromlist=["utcnow"]).utcnow()),
        "account": {"id": user.id, "email": user.email, "full_name": user.full_name, "phone": user.phone,
                    "language": user.language, "notify_channel": user.notify_channel, "created_at": _iso(user.created_at)},
        "health_profile": None if profile is None else {
            "date_of_birth": _iso(profile.date_of_birth), "sex": profile.sex, "blood_group": profile.blood_group,
            "allergies": profile.allergies, "conditions": profile.conditions,
            "current_medications": profile.current_medications, "ai_consent": profile.ai_consent,
            "share_history": profile.share_history, "no_show_count": profile.no_show_count,
        },
        "family_members": [
            {"full_name": d.full_name, "relation": d.relation, "date_of_birth": _iso(d.date_of_birth),
             "allergies": d.allergies, "conditions": d.conditions}
            for d in db.scalars(select(Dependent).where(Dependent.owner_id == user.id)).all()
        ],
        "appointments": out_appts,
        "vitals": [
            {"recorded_at": _iso(v.recorded_at), "source": v.source, "severity": v.severity, "bp_systolic": v.bp_systolic,
             "bp_diastolic": v.bp_diastolic, "pulse": v.pulse, "temperature_c": v.temperature_c, "spo2": v.spo2,
             "resp_rate": v.resp_rate, "weight_kg": v.weight_kg, "height_cm": v.height_cm, "glucose_mg_dl": v.glucose_mg_dl}
            for v in db.scalars(select(Vitals).where(Vitals.patient_id == user.id)).all()
        ],
        "diagnoses": [
            {"code": d.code, "title": d.title, "primary": d.is_primary, "appointment_id": d.appointment_id}
            for d in db.scalars(select(Diagnosis).where(Diagnosis.patient_id == user.id)).all()
        ],
        "documents": [
            {"filename": d.filename, "content_type": d.content_type, "size_bytes": d.size_bytes,
             "uploaded_at": _iso(d.created_at)}
            for d in db.scalars(select(PatientDocument).where(PatientDocument.patient_id == user.id)).all()
        ],
        "payments": [
            {"appointment_id": p.appointment_id, "amount_minor_units": p.amount, "currency": p.currency,
             "status": p.status, "created_at": _iso(p.created_at)}
            for p in db.scalars(select(Payment).where(Payment.patient_id == user.id)).all()
        ],
        "follow_ups": [
            {"due_date": _iso(f.due_date), "reason": f.reason, "status": f.status}
            for f in db.scalars(select(FollowUp).where(FollowUp.patient_id == user.id)).all()
        ],
    }


def delete_account(db: Session, user: User) -> dict:
    """Anonymise the account and erase non-clinical personal data."""
    old_email, old_phone = user.email, user.phone

    # 1) release any future bookings so slots are not held for a ghost
    active = db.scalars(
        select(Appointment).where(
            Appointment.patient_id == user.id, Appointment.status.in_((APPT_HOLDING, APPT_CONFIRMED))
        )
    ).all()
    for a in active:
        booking.cancel_appointment(db, a.id, by_user_id=user.id)

    # 2) erase uploaded files + rows
    root = Path(settings.UPLOAD_DIR)
    docs = db.scalars(select(PatientDocument).where(PatientDocument.patient_id == user.id)).all()
    for d in docs:
        (root / d.storage_key).unlink(missing_ok=True)
        db.delete(d)

    # 3) personal data the clinic need not retain
    db.execute(delete(PatientProfile).where(PatientProfile.user_id == user.id))
    db.execute(delete(Dependent).where(Dependent.owner_id == user.id))
    db.execute(delete(WaitlistEntry).where(WaitlistEntry.patient_id == user.id))
    db.execute(delete(GoogleCredential).where(GoogleCredential.user_id == user.id))
    to_addrs = [a for a in (old_email, old_phone) if a]
    if to_addrs:
        db.execute(delete(EmailOutbox).where(EmailOutbox.to_email.in_(to_addrs)))

    # 4) de-identify + close the login (clinical rows stay, linked to an anonymous id)
    user.email = f"deleted-{user.id}@deleted.invalid"
    user.full_name = "Deleted patient"
    user.phone = None
    user.password_hash = "!"  # never matches a bcrypt check
    user.is_active = False
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    return {"anonymised": True, "documents_erased": len(docs), "future_appointments_cancelled": len(active)}
