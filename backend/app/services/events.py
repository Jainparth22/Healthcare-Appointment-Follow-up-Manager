"""Appointment event log + append-only audit log.

Both helpers only ``db.add`` — the caller owns the transaction, so an event is
committed atomically with the state change it describes (and rolled back with it).
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AppointmentEvent, AuditLog

# Event type vocabulary (kept as constants so typos fail loudly in tests).
HELD = "held"
CONFIRMED = "confirmed"
SYMPTOMS = "symptoms_submitted"
RESCHEDULED = "rescheduled"
CANCELLED = "cancelled"
EXPIRED = "hold_expired"
CHECKED_IN = "checked_in"
NO_SHOW = "no_show"
COMPLETED = "completed"
SUMMARY_APPROVED = "summary_approved"
SUMMARY_AMENDED = "summary_amended"
LEAVE_CANCELLED = "cancelled_by_leave"
PAID = "paid"
WAITLIST_OFFERED = "waitlist_offered"


def record(db: Session, appointment_id: int, type_: str, actor_id: int | None = None, **meta) -> None:
    db.add(
        AppointmentEvent(
            appointment_id=appointment_id,
            type=type_,
            actor_id=actor_id,
            meta_json=json.dumps(meta, default=str) if meta else None,
        )
    )


def timeline(db: Session, appointment_id: int) -> list[dict]:
    rows = db.scalars(
        select(AppointmentEvent)
        .where(AppointmentEvent.appointment_id == appointment_id)
        .order_by(AppointmentEvent.at, AppointmentEvent.id)
    ).all()
    return [
        {
            "type": r.type,
            "at": r.at.isoformat(),
            "actor_id": r.actor_id,
            "meta": json.loads(r.meta_json) if r.meta_json else {},
        }
        for r in rows
    ]


def audit(
    db: Session,
    *,
    actor,
    action: str,
    resource: str,
    resource_id: int | None = None,
    patient_id: int | None = None,
    ip: str | None = None,
    detail: str | None = None,
) -> None:
    """Record that ``actor`` (a User) did ``action`` on a clinical resource."""
    db.add(
        AuditLog(
            actor_id=getattr(actor, "id", None),
            actor_role=getattr(actor, "role", None),
            action=action,
            resource=resource,
            resource_id=resource_id,
            patient_id=patient_id,
            ip=ip,
            detail=detail,
        )
    )
