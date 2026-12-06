"""Waitlist: when a slot frees up, offer it to the first matching patient by
placing a normal HOLD for them (so the same CAS + expiry rules apply). The
patient then confirms through the usual confirm endpoint.
"""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import Conflict, NotFound
from ..models import (
    SLOT_FREE,
    WL_CANCELLED,
    WL_FULFILLED,
    WL_OFFERED,
    WL_WAITING,
    DoctorProfile,
    Slot,
    WaitlistEntry,
)
from . import booking, events, notify_flow
from ..database import utcnow

logger = logging.getLogger(__name__)
WL_LAPSED = "lapsed"


def join(db: Session, patient_id: int, doctor_id: int, date_from: dt.date, date_to: dt.date) -> WaitlistEntry:
    if date_to < date_from:
        raise Conflict("date_to must not be before date_from")
    if (date_to - date_from).days > 60:
        raise Conflict("The waitlist window can be at most 60 days")
    if db.get(DoctorProfile, doctor_id) is None:
        raise NotFound("Doctor not found")
    active = db.scalars(
        select(WaitlistEntry).where(
            WaitlistEntry.patient_id == patient_id, WaitlistEntry.status.in_((WL_WAITING, WL_OFFERED))
        )
    ).all()
    if len(active) >= settings.WAITLIST_MAX_ACTIVE:
        raise Conflict("You have too many active waitlist entries")
    for e in active:
        if e.doctor_id == doctor_id and e.status == WL_WAITING:
            e.date_from, e.date_to = date_from, date_to  # idempotent: update the window
            db.commit()
            return e
    entry = WaitlistEntry(patient_id=patient_id, doctor_id=doctor_id, date_from=date_from, date_to=date_to)
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


def leave(db: Session, patient_id: int, entry_id: int) -> None:
    e = db.get(WaitlistEntry, entry_id)
    if e is None or e.patient_id != patient_id:
        raise NotFound("Waitlist entry not found")
    if e.status in (WL_WAITING, WL_OFFERED):
        e.status = WL_CANCELLED
        db.commit()


def offer_for_slot(db: Session, slot_id: int) -> int | None:
    """Offer a just-freed slot to the first eligible waiting patient.

    Returns the created holding appointment id, or ``None``. Never raises: a
    waitlist problem must not break the cancellation/expiry that triggered it.
    """
    try:
        slot = db.get(Slot, slot_id)
        if slot is None or slot.status != SLOT_FREE or slot.start_time <= utcnow():
            return None
        local_day = slot.start_time.astimezone(ZoneInfo(settings.CLINIC_TZ)).date()
        candidates = db.scalars(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.doctor_id == slot.doctor_id,
                WaitlistEntry.status == WL_WAITING,
                WaitlistEntry.date_from <= local_day,
                WaitlistEntry.date_to >= local_day,
            )
            .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
        ).all()
        for entry in candidates:
            try:
                appt = booking.hold_slot(db, entry.patient_id, slot_id)
            except Conflict:
                continue  # that patient cannot take it (overlap / limit): try the next
            entry.status = WL_OFFERED
            entry.offered_appointment_id = appt.id
            events.record(db, appt.id, events.WAITLIST_OFFERED, None, waitlist_entry=entry.id)
            db.commit()
            db.refresh(appt)
            notify_flow.notify_waitlist_offer(appt)
            return appt.id
    except Exception as exc:  # noqa: BLE001
        logger.warning("waitlist offer for slot %s failed: %s", slot_id, exc)
        db.rollback()
    return None


def on_confirmed(db: Session, appointment_id: int) -> None:
    for e in db.scalars(
        select(WaitlistEntry).where(
            WaitlistEntry.offered_appointment_id == appointment_id, WaitlistEntry.status == WL_OFFERED
        )
    ).all():
        e.status = WL_FULFILLED
    db.commit()


def on_holds_expired(db: Session, appointment_ids: list[int]) -> None:
    if not appointment_ids:
        return
    for e in db.scalars(
        select(WaitlistEntry).where(
            WaitlistEntry.offered_appointment_id.in_(appointment_ids), WaitlistEntry.status == WL_OFFERED
        )
    ).all():
        e.status = WL_LAPSED  # the offer was not taken in time; they may rejoin
    db.commit()


def offer_freed_slots(db: Session, slot_ids: list[int]) -> int:
    n = 0
    for sid in slot_ids:
        if offer_for_slot(db, sid) is not None:
            n += 1
    return n
