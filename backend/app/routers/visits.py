"""Doctor visit flow (JSON API): daily schedule with pre-visit summaries, and
visit completion → patient-friendly post-visit summary + prescriptions +
medication reminders.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db, utcnow
from ..errors import BadRequest, Conflict, Forbidden, NotFound
from ..infra import idempotency, ratelimit
from ..models import (
    APPROVAL_APPROVED,
    APPT_COMPLETED,
    APPT_CONFIRMED,
    APPT_HOLDING,
    ROLE_DOCTOR,
    SUMMARY_POSTVISIT,
    SUMMARY_PREVISIT,
    Appointment,
    DoctorProfile,
    Prescription,
    Summary,
    User,
)
from ..services import vitals as vitals_service
from ..schemas import (
    AmendNotesIn,
    CompleteVisitIn,
    PrescriptionCheckIn,
    PostVisitSummary,
    PreVisitSummary,
    SummaryEditIn,
)
from ..security import require_role, verify_csrf_header
from ..services import coding, events, followups, health_context, notifications, prescribing, reminders
from ..services.llm.service import generate_postvisit_summary, latest_summary

router = APIRouter(prefix="/api/visits", tags=["visits"])


def _my_doctor(user: User) -> DoctorProfile:
    d = user.doctor_profile
    if d is None:
        raise Forbidden("No doctor profile for this account")
    return d


def _latest_previsit(db: Session, appointment_id: int) -> PreVisitSummary | None:
    row = db.scalars(
        select(Summary)
        .where(Summary.appointment_id == appointment_id, Summary.kind == SUMMARY_PREVISIT)
        .order_by(Summary.created_at.desc())
    ).first()
    if row is None or not row.data_json:
        return None
    try:
        return PreVisitSummary.model_validate_json(row.data_json)
    except Exception:  # noqa: BLE001
        return None


@router.get("/schedule")
def schedule(
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    d = _my_doctor(doctor_user)
    appts = db.scalars(
        select(Appointment)
        .where(
            Appointment.doctor_id == d.id,
            Appointment.status.in_((APPT_HOLDING, APPT_CONFIRMED)),
        )
        .order_by(Appointment.scheduled_start)
    ).all()

    out = []
    for a in appts:
        previsit = _latest_previsit(db, a.id)
        out.append(
            {
                "appointment_id": a.id,
                "patient_name": a.patient.full_name,
                "status": a.status,
                "scheduled_start": a.scheduled_start.isoformat() if a.scheduled_start else None,
                "symptoms": a.symptoms,
                "urgency": previsit.urgency_level if previsit else None,
                "chief_complaint": previsit.chief_complaint if previsit else None,
                "suggested_questions": previsit.suggested_questions if previsit else [],
                "red_flags": previsit.red_flags if previsit else [],
                "vitals_severity": (lambda vs: vs[0].severity if vs else None)(vitals_service.for_appointment(db, a.id)),
                "visit_type": a.visit_type,
                "meeting_url": a.meeting_url,
                "checked_in": a.checked_in_at is not None,
            }
        )
    return out


@router.get("/pending-approvals")
def pending_approvals(
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """Completed visits whose AI summary still waits for this doctor's approval."""
    d = _my_doctor(doctor_user)
    rows = db.scalars(
        select(Summary)
        .join(Appointment, Appointment.id == Summary.appointment_id)
        .where(
            Appointment.doctor_id == d.id,
            Summary.kind == SUMMARY_POSTVISIT,
            Summary.approval_status == "pending",
        )
        .order_by(Summary.id)
    ).all()
    out = []
    for s in rows:
        a = db.get(Appointment, s.appointment_id)
        # only the newest summary of an appointment can be pending-and-current
        if latest_summary(db, a.id, SUMMARY_POSTVISIT).id != s.id:
            continue
        item = _summary_body(a, s)
        item["patient_name"] = a.patient.full_name
        item["scheduled_start"] = a.scheduled_start.isoformat() if a.scheduled_start else None
        out.append(item)
    return out


@router.get("/appointments/{appointment_id}/previsit")
def view_previsit(
    appointment_id: int,
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    d = _my_doctor(doctor_user)
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.doctor_id != d.id:
        raise Forbidden("Not your appointment")
    previsit = _latest_previsit(db, appointment_id)
    return {
        "appointment_id": appt.id,
        "patient_name": appt.patient.full_name,
        "symptoms": appt.symptoms,
        "previsit": previsit.model_dump() if previsit else None,
    }


def _own_appointment(db: Session, doctor: DoctorProfile, appointment_id: int) -> Appointment:
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.doctor_id != doctor.id:
        raise Forbidden("Not your appointment")
    return appt


def _summary_body(appt: Appointment, row: Summary | None) -> dict:
    if row is None or not row.data_json:
        return {"appointment_id": appt.id, "postvisit": None}
    return {
        "appointment_id": appt.id,
        "summary_id": row.id,
        "postvisit": PostVisitSummary.model_validate_json(row.data_json).model_dump(),
        "source": row.status,
        "approval_status": row.approval_status,
        "edited_by_doctor": row.edited_by_doctor,
    }


def _prescription_rows(db: Session, appt: Appointment) -> list[Prescription]:
    return list(db.scalars(select(Prescription).where(Prescription.appointment_id == appt.id)).all())


def _prescription_out(p: Prescription, reminders_scheduled: int | None = None) -> dict:
    out = {
        "id": p.id,
        "medication_name": p.medication_name,
        "dosage": p.dosage,
        "frequency": p.frequency,
        "duration_days": p.duration_days,
    }
    if reminders_scheduled is not None:
        out["reminders_scheduled"] = reminders_scheduled
    return out


def _check_visit_started(appt: Appointment) -> None:
    """A visit can only be completed once it has (almost) started."""
    if appt.scheduled_start is None:
        return
    earliest = appt.scheduled_start - dt.timedelta(minutes=settings.COMPLETE_EARLY_GRACE_MINUTES)
    if utcnow() < earliest:
        raise Conflict(
            "This visit has not started yet; it can be completed shortly before its scheduled time"
        )


@router.post("/appointments/{appointment_id}/complete")
def complete_visit(
    appointment_id: int,
    payload: CompleteVisitIn,
    request: Request,
    _csrf: None = Depends(verify_csrf_header),
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """Complete a visit **atomically**.

    The (slow, fallible) LLM draft is produced first, with no write transaction
    open. Then summary, status, prescriptions and reminders are written in ONE
    transaction guarded by a compare-and-swap on ``status='confirmed'`` - so a
    crash can never leave a "completed" visit without its summary/prescriptions,
    and two concurrent completions cannot both win.
    """
    if not ratelimit.allow("complete_visit", str(doctor_user.id), limit=20, window_seconds=300):
        raise BadRequest("Too many requests; please slow down")
    idem_key = request.headers.get("Idempotency-Key")
    cached = idempotency.get_cached("complete", idem_key, doctor_user.id) if idem_key else None
    if cached:
        return JSONResponse(cached["body"], status_code=cached["status_code"])
    d = _my_doctor(doctor_user)
    appt = _own_appointment(db, d, appointment_id)

    if appt.status == APPT_COMPLETED:
        # Idempotent replay: return what was actually stored.
        body = _summary_body(appt, latest_summary(db, appt.id, SUMMARY_POSTVISIT))
        if body.get("postvisit") is None:
            raise Conflict("This visit is already completed")
        body.update(
            status=appt.status,
            prescriptions=[_prescription_out(p) for p in _prescription_rows(db, appt)],
        )
        if idem_key:
            idempotency.store("complete", idem_key, doctor_user.id, 200, body)
        return JSONResponse(body, status_code=200)
    if appt.status != APPT_CONFIRMED:
        raise Conflict("Only confirmed appointments can be completed")
    _check_visit_started(appt)

    # Prescribing safety: allergies / dangerous interactions need an explicit, reasoned override.
    findings = prescribing.check(db, appt, payload.prescriptions)
    blocking = [f for f in findings if f.level == "block"]
    if blocking and not payload.acknowledge_warnings:
        return JSONResponse(
            {
                "detail": "The prescription safety check found a problem. Review it, or acknowledge with a reason to proceed.",
                "findings": [f.as_dict() for f in findings],
            },
            status_code=409,
        )
    if blocking and len((payload.override_reason or "").strip()) < 5:
        raise BadRequest("Please give a short reason for overriding the safety warning")

    today = dt.datetime.now(ZoneInfo(settings.CLINIC_TZ)).date()
    diagnoses = coding.prepare(db, payload.diagnoses)  # validated before anything is written

    # 1) LLM draft first - nothing is written yet.
    summary = generate_postvisit_summary(
        db, appt, payload.doctor_notes, payload.prescriptions, commit=False,
        allow_llm=health_context.ai_consent(db, appt.patient_id), extra_context=coding.as_text(diagnoses),
    )

    # 2) CAS the status; the loser of a race rolls everything (incl. its draft) back.
    res = db.execute(
        update(Appointment)
        .where(Appointment.id == appt.id, Appointment.status == APPT_CONFIRMED)
        .values(status=APPT_COMPLETED, doctor_notes=payload.doctor_notes)
    )
    if res.rowcount != 1:
        db.rollback()
        raise Conflict("This visit was just completed by another request")

    # 3) Prescriptions + reminders in the same transaction.
    created: list[tuple[Prescription, int]] = []
    for p in payload.prescriptions:
        tpd_list, is_prn = reminders.parse_frequency(p.frequency or "")
        times = len(tpd_list) if tpd_list else (0 if is_prn else 1)
        presc = Prescription(
            appointment_id=appt.id,
            patient_id=appt.patient_id,
            doctor_id=d.id,
            medication_name=p.medication_name,
            dosage=p.dosage,
            frequency=p.frequency,
            times_per_day=times,
            duration_days=p.duration_days,
            instructions=p.instructions,
            start_date=today,
        )
        db.add(presc)
        db.flush()
        created.append((presc, reminders.generate_reminders(db, presc, commit=False)))
    coding.save(db, appt, doctor_user.id, diagnoses)
    follow_up = None
    if payload.follow_up_days:
        follow_up = followups.create(db, appt, payload.follow_up_days, payload.follow_up_reason)
    followups.mark_done_for_appointment(db, appt)
    events.record(db, appt.id, events.COMPLETED, doctor_user.id, prescriptions=len(created))
    if blocking:
        events.record(db, appt.id, "safety_override", doctor_user.id,
                      reason=(payload.override_reason or "").strip(),
                      findings=[f.message for f in blocking])
        events.audit(db, actor=doctor_user, action="override_prescribing_warning", resource="appointment",
                     resource_id=appt.id, patient_id=appt.patient_id)
    db.commit()
    db.refresh(appt)
    db.refresh(summary)

    if summary.approval_status == APPROVAL_APPROVED:
        notifications.notify_postvisit_ready(
            appt, PostVisitSummary.model_validate_json(summary.data_json)
        )

    body = _summary_body(appt, summary)
    body.update(
        status=appt.status,
        prescriptions=[_prescription_out(p, n) for p, n in created],
        approval_required=summary.approval_status != APPROVAL_APPROVED,
        safety_findings=[f.as_dict() for f in findings],
        diagnoses=diagnoses,
        follow_up=followups.to_dict(follow_up) if follow_up is not None else None,
        frequency_warnings=[
            f"Could not understand frequency {p.frequency!r} for {p.medication_name}; scheduled once daily"
            for p in payload.prescriptions
            if p.frequency and not reminders.parse_frequency(p.frequency)[1]
        ],
    )
    if idem_key:
        idempotency.store("complete", idem_key, doctor_user.id, 200, body)
    return JSONResponse(body, status_code=200)


@router.post("/appointments/{appointment_id}/check-prescription")
def check_prescription(
    appointment_id: int,
    payload: PrescriptionCheckIn,
    _csrf: None = Depends(verify_csrf_header),
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """Run the safety check without saving anything (the form calls this live)."""
    appt = _own_appointment(db, _my_doctor(doctor_user), appointment_id)
    return {"findings": [f.as_dict() for f in prescribing.check(db, appt, payload.prescriptions)]}


@router.get("/appointments/{appointment_id}/summary")
def get_postvisit_draft(
    appointment_id: int,
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """The latest post-visit summary (draft or approved) for the doctor to review."""
    appt = _own_appointment(db, _my_doctor(doctor_user), appointment_id)
    return _summary_body(appt, latest_summary(db, appt.id, SUMMARY_POSTVISIT))


def _attach_translation(row: Summary, data: PostVisitSummary, appt: Appointment) -> None:
    """Best-effort: translate the approved text into the patient's language."""
    lang = getattr(appt.patient, "language", "en") or "en"
    if lang == "en":
        return
    from ..schemas import PostVisitDraft
    from ..services.llm.assistant import translate_postvisit

    out = translate_postvisit(
        PostVisitDraft(
            summary_text=data.summary_text,
            follow_up_steps=data.follow_up_steps,
            warning_signs=data.warning_signs,
        ),
        lang,
    )
    if out is not None:
        row.translation_lang = lang
        row.translation_json = out.model_dump_json()


@router.post("/appointments/{appointment_id}/summary/approve")
def approve_postvisit(
    appointment_id: int,
    payload: SummaryEditIn,
    _csrf: None = Depends(verify_csrf_header),
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """Approve (optionally after editing) the pending draft and release it to the patient."""
    appt = _own_appointment(db, _my_doctor(doctor_user), appointment_id)
    row = latest_summary(db, appt.id, SUMMARY_POSTVISIT)
    if row is None or not row.data_json:
        raise NotFound("No post-visit summary to approve")
    if row.approval_status == APPROVAL_APPROVED:
        return _summary_body(appt, row)  # idempotent

    data = PostVisitSummary.model_validate_json(row.data_json)
    edits = payload.model_dump(exclude_none=True)
    if edits:
        data = data.model_copy(update=edits)
        row.edited_by_doctor = True
    data = data.model_copy(update={"validation_issues": []})  # reviewed by a human
    row.data_json = data.model_dump_json()
    row.approval_status = APPROVAL_APPROVED
    row.approved_at = utcnow()
    row.approved_by_id = doctor_user.id
    _attach_translation(row, data, appt)
    events.record(db, appt.id, events.SUMMARY_APPROVED, doctor_user.id, edited=row.edited_by_doctor)
    events.audit(db, actor=doctor_user, action="approve_summary", resource="summary",
                 resource_id=row.id, patient_id=appt.patient_id)
    db.commit()
    db.refresh(row)
    notifications.notify_postvisit_ready(appt, data)
    return _summary_body(appt, row)


@router.post("/appointments/{appointment_id}/amend")
def amend_notes(
    appointment_id: int,
    payload: AmendNotesIn,
    _csrf: None = Depends(verify_csrf_header),
    doctor_user: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """Correct the notes of a completed visit and regenerate the draft.

    The previously approved summary stays visible to the patient until the new
    draft is approved; the old row is kept for audit.
    """
    appt = _own_appointment(db, _my_doctor(doctor_user), appointment_id)
    if appt.status != APPT_COMPLETED:
        raise Conflict("Only completed visits can be amended")
    appt.doctor_notes = payload.doctor_notes
    summary = generate_postvisit_summary(
        db, appt, payload.doctor_notes, _prescription_rows(db, appt), commit=False,
        allow_llm=health_context.ai_consent(db, appt.patient_id),
    )
    events.record(db, appt.id, events.SUMMARY_AMENDED, doctor_user.id)
    events.audit(db, actor=doctor_user, action="amend_notes", resource="appointment",
                 resource_id=appt.id, patient_id=appt.patient_id)
    db.commit()
    db.refresh(summary)
    if summary.approval_status == APPROVAL_APPROVED:
        notifications.notify_postvisit_ready(
            appt, PostVisitSummary.model_validate_json(summary.data_json)
        )
    return _summary_body(appt, summary)
