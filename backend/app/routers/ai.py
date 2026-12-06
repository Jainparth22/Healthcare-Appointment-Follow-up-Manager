"""AI helper endpoints: specialty recommendation, grounded Q&A, note drafting."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..errors import BadRequest, Conflict, Forbidden, NotFound
from ..infra import ratelimit
from ..models import (
    ROLE_DOCTOR,
    ROLE_PATIENT,
    SUMMARY_POSTVISIT,
    Appointment,
    DoctorProfile,
    Prescription,
    User,
)
from ..schemas import AI_DISCLAIMER, PostVisitSummary
from ..security import require_role, verify_csrf_header
from ..services import events
from ..services.llm import assistant
from ..services.llm.service import latest_summary

router = APIRouter(prefix="/api/ai", tags=["ai"])


class RecommendIn(BaseModel):
    symptoms: str = Field(min_length=1, max_length=2000)


class AskIn(BaseModel):
    appointment_id: int
    question: str = Field(min_length=1, max_length=500)


class DraftIn(BaseModel):
    shorthand: str = Field(min_length=1, max_length=3000)


@router.post("/recommend")
def recommend(
    payload: RecommendIn,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    """Which kind of doctor should I see? (rule based; no data leaves the server)"""
    result = assistant.recommend_specialties(payload.symptoms)
    docs = db.scalars(select(DoctorProfile).where(DoctorProfile.active.is_(True))).all()
    wanted = [s.lower() for s in result["specialties"]]
    result["doctors"] = [
        {"id": d.id, "full_name": d.user.full_name, "specialisation": d.specialisation}
        for d in docs
        if any(w[:5] in d.specialisation.lower() or d.specialisation.lower()[:5] in w for w in wanted)
    ][:6]
    return result


@router.post("/ask")
def ask(
    payload: AskIn,
    request: Request,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    """Questions about the patient's OWN visit, answered only from the doctor-approved record."""
    if not ratelimit.allow("ask_ai", str(patient.id), limit=15, window_seconds=600):
        raise BadRequest("Too many questions; please slow down")
    appt = db.get(Appointment, payload.appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.patient_id != patient.id:
        raise Forbidden("Not your appointment")
    row = latest_summary(db, appt.id, SUMMARY_POSTVISIT)
    approved = row is not None and row.approval_status == "approved" and row.data_json
    if not approved:
        raise Conflict("Your doctor has not released the summary for this visit yet")

    data = PostVisitSummary.model_validate_json(row.data_json)
    rx = db.scalars(select(Prescription).where(Prescription.appointment_id == appt.id)).all()
    record = "\n".join(
        [
            f"Summary: {data.summary_text}",
            "Medicines: " + "; ".join(data.medication_schedule or [p.medication_name for p in rx]),
            "Follow-up: " + "; ".join(data.follow_up_steps),
            "Warning signs: " + "; ".join(data.warning_signs),
        ]
    )
    result = assistant.answer_question(payload.question, record)
    events.audit(db, actor=patient, action="ask_ai", resource="appointment", resource_id=appt.id,
                 patient_id=patient.id, ip=request.client.host if request.client else None)
    db.commit()
    result["disclaimer"] = AI_DISCLAIMER
    return result


@router.post("/draft-notes")
def draft_notes(
    payload: DraftIn,
    _csrf: None = Depends(verify_csrf_header),
    doctor: User = Depends(require_role(ROLE_DOCTOR)),
):
    """Doctor shorthand -> structured notes. A DRAFT: the doctor reviews before saving."""
    if not ratelimit.allow("draft_notes", str(doctor.id), limit=30, window_seconds=600):
        raise BadRequest("Too many requests; please slow down")
    return assistant.draft_notes(payload.shorthand)
