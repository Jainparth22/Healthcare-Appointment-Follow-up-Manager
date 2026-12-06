"""Admin operations: staff accounts, user (de)activation, audit-log viewer and
the analytics numbers an admin actually decides with."""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter, defaultdict

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..database import get_db, utcnow
from ..errors import Conflict, NotFound
from ..infra import ratelimit  # noqa: F401  (kept for parity with sibling routers)
import datetime as _dt

from ..models import (
    PAY_PAID,
    PAY_REFUNDED,
    DoctorBlock,
    Payment,
    APPT_CANCELLED,
    APPT_COMPLETED,
    APPT_NO_SHOW,
    FU_BOOKED,
    FU_DONE,
    FU_PENDING,
    OUTBOX_DEAD,
    OUTBOX_PENDING,
    ROLE_ADMIN,
    ROLE_STAFF,
    SLOT_BOOKED,
    SLOT_FREE,
    SLOT_HELD,
    Appointment,
    AuditLog,
    DoctorProfile,
    EmailOutbox,
    FollowUp,
    Slot,
    Summary,
    User,
    WaitlistEntry,
)
from ..security import get_current_user, require_role, verify_csrf_header
from ..services.accounts import register_user
from ..validators import Email

router = APIRouter(prefix="/api/admin", tags=["admin-ops"], dependencies=[Depends(require_role(ROLE_ADMIN))])


class StaffIn(BaseModel):
    email: Email
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=40)


class ActiveIn(BaseModel):
    active: bool


class BlockIn(BaseModel):
    block_date: _dt.date
    start_time: _dt.time
    end_time: _dt.time
    reason: str | None = Field(default=None, max_length=255)


@router.post("/staff", status_code=201)
def create_staff(payload: StaffIn, _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)):
    """Front-desk account: can view today's list, check patients in, mark no-shows."""
    u = register_user(
        db, email=payload.email, password=payload.password, full_name=payload.full_name,
        phone=payload.phone, role=ROLE_STAFF,
    )
    return {"id": u.id, "email": u.email, "full_name": u.full_name, "role": u.role}


@router.patch("/users/{user_id}/active")
def set_active(
    user_id: int,
    payload: ActiveIn,
    _csrf: None = Depends(verify_csrf_header),
    admin: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """(De)activate an account. Deactivation revokes every token immediately."""
    u = db.get(User, user_id)
    if u is None:
        raise NotFound("User not found")
    if u.id == admin.id and not payload.active:
        raise Conflict("You cannot deactivate your own account")
    u.is_active = payload.active
    if not payload.active:
        u.token_version = (u.token_version or 0) + 1
    db.commit()
    return {"id": u.id, "is_active": u.is_active}


@router.post("/doctors/{doctor_id}/blocks")
def add_block(
    doctor_id: int, payload: BlockIn, _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)
):
    """Partial-day absence (surgery, conference): cancels overlapping bookings and blocks the window."""
    from ..services import booking, notifications, notify_flow, payments

    affected = booking.apply_block(db, doctor_id, payload.block_date, payload.start_time, payload.end_time, payload.reason)
    for a in affected:
        appt = db.get(Appointment, a.appointment_id)
        if appt is not None:
            payments.refund_for_cancellation(db, appt)
    alternatives = booking.suggest_alternatives(db, doctor_id, payload.block_date) if affected else []
    notifications.notify_leave_cancellations(
        affected, payload.block_date, notify_flow.alternatives_text(alternatives)
    )
    return {"cancelled_appointments": len(affected), "patients_notified": [a.patient_email for a in affected]}


@router.get("/doctors/{doctor_id}/blocks")
def list_blocks(doctor_id: int, db: Session = Depends(get_db)):
    rows = db.scalars(
        select(DoctorBlock).where(DoctorBlock.doctor_id == doctor_id).order_by(DoctorBlock.block_date)
    ).all()
    return [{"id": b.id, "block_date": b.block_date.isoformat(), "start_time": b.start_time.isoformat(),
             "end_time": b.end_time.isoformat(), "reason": b.reason} for b in rows]


@router.delete("/doctors/{doctor_id}/blocks/{block_id}")
def delete_block(
    doctor_id: int, block_id: int, _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)
):
    from ..services import booking, waitlist

    freed = booking.remove_block(db, doctor_id, block_id)
    waitlist.offer_freed_slots(db, freed)
    return {"detail": "block removed", "reopened_slots": len(freed)}


@router.get("/audit")
def audit_log(
    patient_id: int | None = None,
    actor_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
    if patient_id is not None:
        q = q.where(AuditLog.patient_id == patient_id)
    if actor_id is not None:
        q = q.where(AuditLog.actor_id == actor_id)
    return [
        {
            "id": r.id, "at": r.at.isoformat(), "actor_id": r.actor_id, "actor_role": r.actor_role,
            "action": r.action, "resource": r.resource, "resource_id": r.resource_id,
            "patient_id": r.patient_id, "ip": r.ip,
        }
        for r in db.scalars(q).all()
    ]


def _clinical_block(db: Session, since) -> dict:
    from ..models import Diagnosis, Vitals

    top = db.execute(
        select(Diagnosis.code, Diagnosis.title, func.count(Diagnosis.id))
        .where(Diagnosis.created_at >= since, Diagnosis.is_primary.is_(True))
        .group_by(Diagnosis.code, Diagnosis.title).order_by(func.count(Diagnosis.id).desc()).limit(10)
    ).all()
    sev = dict(db.execute(select(Vitals.severity, func.count(Vitals.id)).where(Vitals.recorded_at >= since)
                          .group_by(Vitals.severity)).all())
    return {"top_primary_diagnoses": [{"code": c, "title": t, "count": n} for c, t, n in top],
            "vitals_by_severity": sev}


def _payments_block(db: Session, since) -> dict:
    rows = db.scalars(select(Payment).where(Payment.created_at >= since)).all()
    paid = [p for p in rows if p.status == PAY_PAID]
    refunded = [p for p in rows if p.status == PAY_REFUNDED]
    return {
        "collected_minor_units": sum(p.amount for p in paid),
        "refunded_minor_units": sum(p.amount for p in refunded),
        "paid_count": len(paid),
        "refunded_count": len(refunded),
        "by_provider": dict(Counter(p.provider for p in paid)),
    }


def analytics_payload(db: Session, days: int) -> dict:
    now = utcnow()
    since = now - dt.timedelta(days=days)

    appts = db.scalars(select(Appointment).where(Appointment.created_at >= since)).all()
    by_day: Counter[str] = Counter(a.created_at.date().isoformat() for a in appts)
    status = Counter(a.status for a in appts)
    finished = status[APPT_COMPLETED] + status[APPT_NO_SHOW]
    cancelled = [a for a in appts if a.status == APPT_CANCELLED]

    # utilisation over the next 14 days, per doctor
    horizon = now + dt.timedelta(days=14)
    util: dict[int, Counter] = defaultdict(Counter)
    for doc_id, st, n in db.execute(
        select(Slot.doctor_id, Slot.status, func.count(Slot.id))
        .where(Slot.start_time > now, Slot.start_time <= horizon)
        .group_by(Slot.doctor_id, Slot.status)
    ).all():
        util[doc_id][st] = n
    doctors = []
    for d in db.scalars(select(DoctorProfile)).all():
        c = util.get(d.id, Counter())
        capacity = c[SLOT_FREE] + c[SLOT_HELD] + c[SLOT_BOOKED]
        doctors.append(
            {
                "doctor_id": d.id, "name": d.user.full_name, "specialisation": d.specialisation,
                "slots_next_14d": capacity,
                "utilisation": round((c[SLOT_BOOKED] + c[SLOT_HELD]) / capacity, 2) if capacity else None,
            }
        )

    summaries = db.scalars(select(Summary).where(Summary.created_at >= since)).all()
    escalations = 0
    for s in summaries:
        if s.kind == "previsit" and s.data_json:
            try:
                escalations += bool(json.loads(s.data_json).get("escalated"))
            except ValueError:
                pass
    lat = [s.latency_ms for s in summaries if s.latency_ms is not None]

    oldest_pending = db.scalar(
        select(func.min(EmailOutbox.created_at)).where(EmailOutbox.status == OUTBOX_PENDING)
    )
    fus = Counter(f.status for f in db.scalars(select(FollowUp)).all())
    overdue = db.scalar(
        select(func.count(FollowUp.id)).where(FollowUp.status == FU_PENDING, FollowUp.due_date < now.date())
    ) or 0
    wl = Counter(w.status for w in db.scalars(select(WaitlistEntry)).all())

    return {
        "window_days": days,
        "appointments": {
            "created": len(appts), "by_day": dict(sorted(by_day.items())), "by_status": dict(status),
            "no_show_rate": round(status[APPT_NO_SHOW] / finished, 3) if finished else None,
            "cancellation_rate": round(len(cancelled) / len(appts), 3) if appts else None,
            "late_cancellations": sum(1 for a in cancelled if a.late_cancel),
        },
        "doctors": doctors,
        "ai": {
            "summaries": len(summaries),
            "fallback_rate": round(sum(1 for s in summaries if s.status == "fallback") / len(summaries), 3)
            if summaries else None,
            "urgency_escalations_by_rules": escalations,
            "avg_latency_ms": round(sum(lat) / len(lat)) if lat else None,
            "pending_doctor_approval": sum(1 for s in summaries if s.approval_status == "pending"),
        },
        "notifications": {
            "dead_letters": db.scalar(select(func.count(EmailOutbox.id)).where(EmailOutbox.status == OUTBOX_DEAD)) or 0,
            "oldest_pending_minutes": round((now - oldest_pending).total_seconds() / 60) if oldest_pending else 0,
        },
        "follow_ups": {
            "pending": fus[FU_PENDING], "booked": fus[FU_BOOKED], "done": fus[FU_DONE], "overdue": overdue,
            "conversion": round((fus[FU_BOOKED] + fus[FU_DONE]) / sum(fus.values()), 2) if fus else None,
        },
        "waitlist": dict(wl),
        "payments": _payments_block(db, since),
        "clinical": _clinical_block(db, since),
    }


@router.get("/analytics")
def analytics(days: int = Query(default=30, ge=1, le=365), db: Session = Depends(get_db)):
    return analytics_payload(db, days)
