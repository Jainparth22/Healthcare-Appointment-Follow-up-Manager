"""Workflow endpoints: follow-ups, waitlist, appointment timeline, front-desk
operations (check-in / no-show), medication adherence, and the doctor's brief."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db, utcnow
from ..errors import Forbidden, NotFound
from ..models import (
    APPT_CONFIRMED,
    FU_PENDING,
    REMINDER_PENDING,
    ROLE_ADMIN,
    ROLE_DOCTOR,
    ROLE_PATIENT,
    ROLE_STAFF,
    WL_OFFERED,
    WL_WAITING,
    Appointment,
    DoctorProfile,
    FollowUp,
    MedicationReminder,
    Prescription,
    User,
    WaitlistEntry,
)
from pydantic import BaseModel, Field

from ..schemas import WaitlistIn
from ..security import get_current_user, require_role, verify_csrf_header
from ..services import booking, events, followups, health_context, waitlist
from ..services import vitals as vitals_service
from ..services.email import enqueue_email
from ..services.llm.service import latest_summary

router = APIRouter(prefix="/api", tags=["workflow"])

_CLINIC_ROLES = (ROLE_DOCTOR, ROLE_ADMIN, ROLE_STAFF)


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _can_view(db: Session, user: User, appt: Appointment) -> None:
    if user.role == ROLE_PATIENT and appt.patient_id == user.id:
        return
    if user.role == ROLE_DOCTOR and user.doctor_profile and appt.doctor_id == user.doctor_profile.id:
        return
    if user.role in (ROLE_ADMIN, ROLE_STAFF):
        return
    raise Forbidden("Not allowed to view this appointment")


# ---------------------------------------------------------------- follow-ups
@router.get("/followups")
def my_followups(patient: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(FollowUp).where(FollowUp.patient_id == patient.id).order_by(FollowUp.due_date)
    ).all()
    return [followups.to_dict(f, db.get(DoctorProfile, f.doctor_id).user.full_name) for f in rows]


@router.get("/doctor/followups")
def doctor_followups(doctor: User = Depends(require_role(ROLE_DOCTOR)), db: Session = Depends(get_db)):
    if doctor.doctor_profile is None:
        raise Forbidden("No doctor profile for this account")
    rows = db.scalars(
        select(FollowUp)
        .where(FollowUp.doctor_id == doctor.doctor_profile.id, FollowUp.status == FU_PENDING)
        .order_by(FollowUp.due_date)
    ).all()
    out = []
    for f in rows:
        d = followups.to_dict(f)
        d["patient_name"] = db.get(User, f.patient_id).full_name
        d["reminders_sent"] = f.reminders_sent
        out.append(d)
    return out


# ------------------------------------------------------------------ waitlist
@router.post("/waitlist", status_code=201)
def join_waitlist(
    payload: WaitlistIn,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    e = waitlist.join(db, patient.id, payload.doctor_id, payload.date_from, payload.date_to)
    return _wl(db, e)


def _wl(db: Session, e: WaitlistEntry) -> dict:
    return {
        "id": e.id, "doctor_id": e.doctor_id,
        "doctor_name": db.get(DoctorProfile, e.doctor_id).user.full_name,
        "date_from": e.date_from.isoformat(), "date_to": e.date_to.isoformat(),
        "status": e.status, "offered_appointment_id": e.offered_appointment_id,
    }


@router.get("/waitlist")
def my_waitlist(patient: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(WaitlistEntry)
        .where(WaitlistEntry.patient_id == patient.id, WaitlistEntry.status.in_((WL_WAITING, WL_OFFERED)))
        .order_by(WaitlistEntry.id)
    ).all()
    return [_wl(db, e) for e in rows]


@router.delete("/waitlist/{entry_id}", status_code=204)
def leave_waitlist(
    entry_id: int,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    waitlist.leave(db, patient.id, entry_id)


# ------------------------------------------------------------------ timeline
@router.get("/appointments/{appointment_id}/timeline")
def appointment_timeline(
    appointment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    _can_view(db, user, appt)
    return {"appointment_id": appt.id, "status": appt.status, "events": events.timeline(db, appt.id)}


# ---------------------------------------------------- front desk operations
def _tz() -> ZoneInfo:
    return ZoneInfo(settings.CLINIC_TZ)


@router.get("/staff/today")
def todays_appointments(
    user: User = Depends(require_role(*_CLINIC_ROLES)), db: Session = Depends(get_db)
):
    """Every active appointment today (clinic time). Doctors see only their own."""
    now_local = utcnow().astimezone(_tz())
    start = dt.datetime.combine(now_local.date(), dt.time.min, tzinfo=_tz()).astimezone(dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    q = select(Appointment).where(
        Appointment.scheduled_start >= start,
        Appointment.scheduled_start < end,
        Appointment.status.in_((APPT_CONFIRMED, "completed", "no_show")),
    )
    if user.role == ROLE_DOCTOR:
        q = q.where(Appointment.doctor_id == (user.doctor_profile.id if user.doctor_profile else -1))
    rows = db.scalars(q.order_by(Appointment.scheduled_start)).all()
    # Queue token: arrival order per doctor (first checked-in = 1), for the waiting-room board.
    arrivals: dict[int, list[int]] = {}
    for a in sorted((x for x in rows if x.checked_in_at), key=lambda x: x.checked_in_at):
        arrivals.setdefault(a.doctor_id, []).append(a.id)
    out = []
    for a in rows:
        pv = latest_summary(db, a.id, "previsit")
        urgency = None
        if pv is not None and pv.data_json:
            import json

            urgency = json.loads(pv.data_json).get("urgency_level")
        out.append(
            {
                "appointment_id": a.id, "status": a.status,
                "start": a.scheduled_start.isoformat(), "patient_name": a.patient.full_name,
                "doctor_name": a.doctor.user.full_name, "visit_type": a.visit_type,
                "checked_in": a.checked_in_at is not None, "urgency": urgency,
                "vitals_severity": (lambda vs: vs[0].severity if vs else None)(vitals_service.for_appointment(db, a.id)),
                "token": (arrivals.get(a.doctor_id, []).index(a.id) + 1) if a.id in arrivals.get(a.doctor_id, []) else None,
            }
        )
    return out


def _clinic_actor_check(user: User, appt: Appointment) -> None:
    if user.role == ROLE_DOCTOR and not (user.doctor_profile and user.doctor_profile.id == appt.doctor_id):
        raise Forbidden("Not your appointment")


class WalkInIn(BaseModel):
    slot_id: int
    full_name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=40)
    symptoms: str | None = Field(default=None, max_length=2000)
    check_in: bool = True


@router.post("/staff/walk-in", status_code=201)
def walk_in(
    payload: WalkInIn,
    _csrf: None = Depends(verify_csrf_header),
    staff: User = Depends(require_role(ROLE_ADMIN, ROLE_STAFF)),
    db: Session = Depends(get_db),
):
    """Book (and optionally check in) a patient who is at the desk or on the phone."""
    from ..services import walkin

    appt, created = walkin.book_for_patient(
        db, staff, slot_id=payload.slot_id, full_name=payload.full_name, email=payload.email or None,
        phone=payload.phone, symptoms=payload.symptoms, check_in=payload.check_in,
    )
    return {"appointment_id": appt.id, "status": appt.status, "patient_id": appt.patient_id,
            "new_account": created, "checked_in": appt.checked_in_at is not None}


@router.get("/staff/doctors/{doctor_id}/slots")
def staff_slots(
    doctor_id: int,
    date: str | None = None,
    user: User = Depends(require_role(ROLE_ADMIN, ROLE_STAFF)),
    db: Session = Depends(get_db),
):
    """Free slots for the desk, including ones that started in the last 30 minutes."""
    day = dt.date.fromisoformat(date) if date else dt.datetime.now(_tz()).date()
    booking.ensure_slots_for_date(db, doctor_id, day)
    start, end = booking._day_bounds_utc(day)
    from ..models import SLOT_FREE, Slot

    rows = db.scalars(
        select(Slot).where(
            Slot.doctor_id == doctor_id, Slot.status == SLOT_FREE,
            Slot.start_time >= start, Slot.start_time < end, Slot.end_time > utcnow(),
        ).order_by(Slot.start_time)
    ).all()
    return [{"id": s.id, "start_time": s.start_time.isoformat(), "end_time": s.end_time.isoformat()} for s in rows]


@router.post("/staff/appointments/{appointment_id}/check-in")
def check_in(
    appointment_id: int,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(*_CLINIC_ROLES)),
    db: Session = Depends(get_db),
):
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    _clinic_actor_check(user, appt)
    appt = booking.check_in(db, appointment_id, user.id)
    return {"appointment_id": appt.id, "checked_in_at": appt.checked_in_at.isoformat()}


@router.post("/staff/appointments/{appointment_id}/no-show")
def no_show(
    appointment_id: int,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(*_CLINIC_ROLES)),
    db: Session = Depends(get_db),
):
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    _clinic_actor_check(user, appt)
    appt = booking.mark_no_show(db, appointment_id, user.id)
    enqueue_email(
        to_email=appt.patient.email,
        subject="We missed you at your appointment",
        text=(
            f"Hi {appt.patient.full_name},\n\nWe did not see you at your appointment with "
            f"Dr. {appt.doctor.user.full_name}. You can rebook from your patient portal: "
            f"{settings.BASE_URL}/patient/doctors\n\n- {settings.EMAIL_FROM_NAME}"
        ),
        kind="no_show",
        dedupe_key=f"appt:{appt.id}:no_show",
        related_appointment_id=appt.id,
    )
    return {"appointment_id": appt.id, "status": appt.status}


# ------------------------------------------------------------ medication
@router.get("/reminders/mine")
def my_reminders(patient: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    """Upcoming + recent doses and a simple adherence figure for the last 14 days."""
    now = utcnow()
    rows = db.scalars(
        select(MedicationReminder)
        .where(
            MedicationReminder.patient_id == patient.id,
            MedicationReminder.scheduled_at >= now - dt.timedelta(days=14),
            MedicationReminder.scheduled_at <= now + dt.timedelta(days=7),
        )
        .order_by(MedicationReminder.scheduled_at)
    ).all()
    names = {p.id: p for p in db.scalars(select(Prescription).where(Prescription.patient_id == patient.id)).all()}
    due = [r for r in rows if r.scheduled_at <= now]
    taken = [r for r in due if r.acknowledged_at is not None]
    return {
        "adherence_14d": round(len(taken) / len(due), 2) if due else None,
        "doses": [
            {
                "id": r.id,
                "medication": names[r.prescription_id].medication_name if r.prescription_id in names else None,
                "dosage": names[r.prescription_id].dosage if r.prescription_id in names else None,
                "scheduled_at": r.scheduled_at.isoformat(),
                "status": r.status,
                "taken": r.acknowledged_at is not None,
            }
            for r in rows
        ],
    }


@router.post("/reminders/{reminder_id}/ack")
def ack_reminder(
    reminder_id: int,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    r = db.get(MedicationReminder, reminder_id)
    if r is None:
        raise NotFound("Reminder not found")
    if r.patient_id != patient.id:
        raise Forbidden("Not your reminder")
    if r.acknowledged_at is None:
        r.acknowledged_at = utcnow()
        db.commit()
    return {"id": r.id, "taken": True}


# -------------------------------------------------------------- doctor brief
@router.get("/visits/appointments/{appointment_id}/brief")
def doctor_brief(
    appointment_id: int,
    request: Request,
    doctor: User = Depends(require_role(ROLE_DOCTOR)),
    db: Session = Depends(get_db),
):
    """One-page brief: who, why, red flags, context, and what happened before."""
    import json

    if doctor.doctor_profile is None:
        raise Forbidden("No doctor profile for this account")
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.doctor_id != doctor.doctor_profile.id:
        raise Forbidden("Not your appointment")
    pv = latest_summary(db, appt.id, "previsit")
    previsit = json.loads(pv.data_json) if pv is not None and pv.data_json else None
    events.audit(
        db, actor=doctor, action="view_brief", resource="appointment", resource_id=appt.id,
        patient_id=appt.patient_id, ip=_ip(request),
    )
    db.commit()
    return {
        "appointment_id": appt.id,
        "visit_type": appt.visit_type,
        "meeting_url": appt.meeting_url,
        "scheduled_start": appt.scheduled_start.isoformat() if appt.scheduled_start else None,
        "patient": health_context.subject_context(db, appt),
        "vitals": [vitals_service.to_dict(v) for v in vitals_service.for_appointment(db, appt.id)],
        "previous_vitals": (lambda p: vitals_service.to_dict(p) if p else None)(
            vitals_service.latest_for_patient(db, appt.patient_id, exclude_appointment=appt.id)),
        "symptoms": appt.symptoms,
        "intake": health_context.intake_text(appt) or None,
        "previsit": previsit,
        "history": health_context.history(db, appt),
        "follow_up_visit": appt.follow_up_id is not None,
    }
