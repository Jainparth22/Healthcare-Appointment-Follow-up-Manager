"""Booking service — slot materialisation + the lock-free CAS state machine.

This module owns the correctness of double-booking prevention. The ``slots``
row is the unit of concurrency control; every transition is a single guarded
``UPDATE`` whose ``rowcount`` is the verdict:

    L1  Redis lock (optimisation, fail-open)         infra.locks.slot_lock
    L2  CAS UPDATE ... WHERE status = <expected>     rowcount == 1  → win
    L3  UNIQUE (doctor_id, start_time)               integrity net

No ``SELECT FOR UPDATE`` anywhere, so behaviour is identical on SQLite and
Postgres. Side effects (email, calendar) are NOT done here — callers enqueue
them after the transaction commits, keeping this layer pure and testable.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..database import utcnow
from ..errors import BadRequest, Conflict, Forbidden, NotFound
from . import events
from ..infra.cache import bump_doctor_version, cached_json, doctor_version
from ..infra.locks import slot_lock
from ..models import (
    APPT_CANCELLED,
    APPT_COMPLETED,
    APPT_CONFIRMED,
    APPT_EXPIRED,
    APPT_HOLDING,
    APPT_NO_SHOW,
    FU_BOOKED,
    FU_PENDING,
    SLOT_BLOCKED,
    SLOT_BOOKED,
    SLOT_FREE,
    SLOT_HELD,
    Appointment,
    DoctorLeave,
    Dependent,
    DoctorBlock,
    DoctorProfile,
    FollowUp,
    PatientProfile,
    Slot,
)

logger = logging.getLogger(__name__)
UTC = dt.timezone.utc


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------
def _clinic_tz() -> ZoneInfo:
    return ZoneInfo(settings.CLINIC_TZ)


def _day_bounds_utc(d: dt.date) -> tuple[dt.datetime, dt.datetime]:
    tz = _clinic_tz()
    start_local = dt.datetime.combine(d, dt.time.min).replace(tzinfo=tz)
    end_local = start_local + dt.timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def _is_leave(db: Session, doctor_id: int, d: dt.date) -> bool:
    return db.scalar(
        select(DoctorLeave.id).where(
            DoctorLeave.doctor_id == doctor_id, DoctorLeave.leave_date == d
        )
    ) is not None


# --------------------------------------------------------------------------
# Slot materialisation (idempotent)
# --------------------------------------------------------------------------
def _generate_rows(doctor: DoctorProfile, d: dt.date, blocks: list[tuple[dt.time, dt.time]] | None = None) -> list[dict]:
    tz = _clinic_tz()
    block_windows = [
        (dt.datetime.combine(d, b0).replace(tzinfo=tz), dt.datetime.combine(d, b1).replace(tzinfo=tz))
        for b0, b1 in (blocks or [])
    ]
    now = utcnow()
    dur = dt.timedelta(minutes=doctor.slot_duration_min)
    rows: list[dict] = []
    for wh in doctor.working_hours:
        if wh.day_of_week != d.weekday():
            continue
        cur = dt.datetime.combine(d, wh.start_time).replace(tzinfo=tz)
        end = dt.datetime.combine(d, wh.end_time).replace(tzinfo=tz)
        while cur + dur <= end:
            s_utc = cur.astimezone(UTC)
            e_utc = (cur + dur).astimezone(UTC)
            blocked = any(cur < b1 and cur + dur > b0 for b0, b1 in block_windows)
            if s_utc > now and not blocked:  # never generate past or blocked slots
                rows.append(
                    {
                        "doctor_id": doctor.id,
                        "start_time": s_utc,
                        "end_time": e_utc,
                        "status": SLOT_FREE,
                        "version": 0,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            cur += dur
    return rows


def _insert_ignore(db: Session, rows: list[dict]) -> None:
    """Insert slot rows ignoring conflicts on (doctor_id, start_time).

    Uses the dialect-native ``ON CONFLICT DO NOTHING`` (both SQLite and
    Postgres support it) so concurrent generation never duplicates or errors.
    """
    if not rows:
        return
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(Slot).values(rows).on_conflict_do_nothing(
            index_elements=["doctor_id", "start_time"]
        )
        db.execute(stmt)
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        stmt = sqlite_insert(Slot).values(rows).on_conflict_do_nothing(
            index_elements=["doctor_id", "start_time"]
        )
        db.execute(stmt)
    else:  # portable fallback: per-row savepoint
        for row in rows:
            try:
                with db.begin_nested():
                    db.execute(insert(Slot).values(**row))
            except Exception:  # noqa: BLE001 - unique violation is expected/ignored
                pass


def ensure_slots_for_date(db: Session, doctor_id: int, d: dt.date, *, commit: bool = True) -> None:
    """Lazily materialise a doctor's slots for one date (idempotent)."""
    doctor = db.get(DoctorProfile, doctor_id)
    if doctor is None or not doctor.active:
        return
    if _is_leave(db, doctor_id, d):
        return
    blocks = [
        (b.start_time, b.end_time)
        for b in db.scalars(
            select(DoctorBlock).where(DoctorBlock.doctor_id == doctor_id, DoctorBlock.block_date == d)
        ).all()
    ]
    _insert_ignore(db, _generate_rows(doctor, d, blocks))
    if commit:
        db.commit()


def generate_rolling_window(db: Session, days: int | None = None) -> int:
    """Pre-generate slots for all active doctors over the rolling horizon."""
    days = days or settings.SLOT_WINDOW_DAYS
    today = utcnow().astimezone(_clinic_tz()).date()
    doctors = db.scalars(select(DoctorProfile).where(DoctorProfile.active.is_(True))).all()
    count = 0
    for doctor in doctors:
        for offset in range(days):
            ensure_slots_for_date(db, doctor.id, today + dt.timedelta(days=offset))
            count += 1
    return count


def regenerate_future_free_slots(db: Session, doctor_id: int) -> None:
    """Rebuild future FREE slots after a working-hours change.

    Held/booked slots are preserved (never silently dropped). A booked slot now
    outside the new hours simply remains a valid appointment and is logged.
    """
    now = utcnow()
    # One transaction: patients never observe the gap between delete and re-create.
    db.execute(
        delete(Slot).where(
            Slot.doctor_id == doctor_id, Slot.status == SLOT_FREE, Slot.start_time > now
        )
    )
    today = now.astimezone(_clinic_tz()).date()
    for offset in range(settings.SLOT_WINDOW_DAYS):
        ensure_slots_for_date(db, doctor_id, today + dt.timedelta(days=offset), commit=False)
    db.commit()
    bump_doctor_version(doctor_id)


# --------------------------------------------------------------------------
# Availability (cached)
# --------------------------------------------------------------------------
def get_free_slots(db: Session, doctor_id: int, d: dt.date) -> list[Slot]:
    ensure_slots_for_date(db, doctor_id, d)
    start_utc, end_utc = _day_bounds_utc(d)
    now = utcnow()
    stmt = (
        select(Slot)
        .where(
            Slot.doctor_id == doctor_id,
            Slot.status == SLOT_FREE,
            Slot.start_time >= start_utc,
            Slot.start_time < end_utc,
            Slot.start_time > now,
        )
        .order_by(Slot.start_time)
    )
    return list(db.scalars(stmt).all())


def available_slots_payload(db: Session, doctor_id: int, date_str: str) -> list[dict]:
    """Cache-aside list of available slots (stable JSON, versioned key)."""
    ver = doctor_version(doctor_id)
    key = f"cache:slots:{doctor_id}:{date_str}:{ver}"

    def producer() -> list[dict]:
        d = dt.date.fromisoformat(date_str)
        return [
            {
                "id": s.id,
                "doctor_id": s.doctor_id,
                "start_time": s.start_time.isoformat(),
                "end_time": s.end_time.isoformat(),
                "status": s.status,
            }
            for s in get_free_slots(db, doctor_id, d)
        ]

    return cached_json(key, ttl=60, producer=producer)


# --------------------------------------------------------------------------
# The CAS state machine: hold → confirm → cancel / reschedule / expire
# --------------------------------------------------------------------------
def _live_self_hold(db: Session, patient_id: int, slot: Slot) -> Appointment | None:
    """The HOLDING appointment this patient already has on ``slot``, if any.

    Natural idempotency: "hold slot X" is a request for a *state*, and if the
    caller is already in that state the honest answer is success, not 409. This
    matters because the ``Idempotency-Key`` replay cache lives in Redis and
    degrades to a no-op when Redis is down — without this, a double-clicked
    "Book" during an outage told the patient the slot "was just taken" by the
    very hold they had themselves just placed.
    """
    if slot.status != SLOT_HELD or slot.held_by != patient_id:
        return None
    if slot.hold_expires_at is None or slot.hold_expires_at <= utcnow():
        return None  # expired: let the caller get a Conflict and pick again
    if slot.appointment_id is None:
        return None
    appt = db.get(Appointment, slot.appointment_id)
    if appt is None or appt.status != APPT_HOLDING or appt.patient_id != patient_id:
        return None
    return appt


def _check_patient_limits(db: Session, patient_id: int, slot: Slot) -> None:
    """Abuse / sanity guard: a patient cannot hoard slots or be in two places."""
    active = db.scalars(
        select(Appointment).where(
            Appointment.patient_id == patient_id,
            Appointment.status.in_((APPT_HOLDING, APPT_CONFIRMED)),
        )
    ).all()
    if len(active) >= settings.MAX_ACTIVE_APPOINTMENTS:
        raise Conflict(
            f"You already have {len(active)} active appointments; cancel one before booking another"
        )
    for a in active:
        if (
            a.scheduled_start and a.scheduled_end
            and a.scheduled_start < slot.end_time and a.scheduled_end > slot.start_time
        ):
            raise Conflict("You already have another appointment that overlaps this time")


def hold_slot(
    db: Session,
    patient_id: int,
    slot_id: int,
    *,
    dependent_id: int | None = None,
    visit_type: str = "in_person",
    follow_up_id: int | None = None,
    allow_started: bool = False,
) -> Appointment:
    """Phase 1: reserve a FREE slot for this patient (free → held).

    ``allow_started`` lets front-desk staff book the slot a walk-in patient is
    standing in front of (it may have begun a few minutes ago)."""
    slot = db.get(Slot, slot_id)
    if slot is None:
        raise NotFound("Slot not found")
    if slot.status != SLOT_FREE:
        mine = _live_self_hold(db, patient_id, slot)
        if mine is not None:
            return mine
        raise Conflict("Slot is not available")
    if (slot.end_time if allow_started else slot.start_time) <= utcnow():
        raise Conflict("Slot is in the past")
    # A limit against hoarding. Not exact under simultaneous requests.
    holding = db.scalar(
        select(func.count(Slot.id)).where(
            Slot.held_by == patient_id, Slot.status == SLOT_HELD, Slot.hold_expires_at > utcnow()
        )
    )
    if holding >= settings.MAX_ACTIVE_HOLDS:
        raise Conflict("You are already holding the maximum number of slots; confirm or cancel one")

    if visit_type not in ("in_person", "teleconsult"):
        raise BadRequest("visit_type must be in_person or teleconsult")
    doctor = db.get(DoctorProfile, slot.doctor_id)
    if visit_type == "teleconsult" and not (doctor and doctor.teleconsult_enabled):
        raise Conflict("This doctor does not offer teleconsultations")
    if dependent_id is not None:
        dep = db.get(Dependent, dependent_id)
        if dep is None or dep.owner_id != patient_id:
            raise Forbidden("Not your dependent")
    follow_up = None
    if follow_up_id is not None:
        follow_up = db.get(FollowUp, follow_up_id)
        if follow_up is None or follow_up.patient_id != patient_id:
            raise NotFound("Follow-up not found")
        if follow_up.status != FU_PENDING:
            raise Conflict("This follow-up is already booked or closed")
        if follow_up.doctor_id != slot.doctor_id:
            raise Conflict("A follow-up must be booked with the same doctor")
    _check_patient_limits(db, patient_id, slot)

    with slot_lock(slot_id) as got_lock:
        if not got_lock:
            raise Conflict("Slot is currently being booked by someone else")

        expires = utcnow() + dt.timedelta(minutes=settings.HOLD_MINUTES)
        # L2 CAS — the guarantee.
        res = db.execute(
            update(Slot)
            .where(Slot.id == slot_id, Slot.status == SLOT_FREE)
            .values(
                status=SLOT_HELD,
                held_by=patient_id,
                hold_expires_at=expires,
                version=Slot.version + 1,
            )
        )
        if res.rowcount != 1:
            db.rollback()
            # Truly concurrent double-click: the sibling request won the CAS a
            # microsecond ago. Re-read and hand back *our own* hold if that is
            # who beat us, so only a different patient produces a Conflict.
            fresh = db.get(Slot, slot_id)
            if fresh is not None:
                mine = _live_self_hold(db, patient_id, fresh)
                if mine is not None:
                    return mine
            raise Conflict("Slot was just taken; please pick another")

        appt = Appointment(
            slot_id=slot_id,
            doctor_id=slot.doctor_id,
            patient_id=patient_id,
            status=APPT_HOLDING,
            scheduled_start=slot.start_time,
            scheduled_end=slot.end_time,
            dependent_id=dependent_id,
            visit_type=visit_type,
            follow_up_id=follow_up_id,
        )
        db.add(appt)
        db.flush()  # obtain appt.id
        if visit_type == "teleconsult":
            appt.meeting_url = f"https://meet.jit.si/hcv-{uuid.uuid4().hex[:16]}"
        db.execute(update(Slot).where(Slot.id == slot_id).values(appointment_id=appt.id))
        if follow_up is not None:
            follow_up.status = FU_BOOKED
            follow_up.booked_appointment_id = appt.id
        events.record(db, appt.id, events.HELD, patient_id, slot_id=slot_id, visit_type=visit_type)
        db.commit()
        db.refresh(appt)

    bump_doctor_version(slot.doctor_id)
    return appt


def set_symptoms(db: Session, patient_id: int, appointment_id: int, symptoms: str) -> Appointment:
    appt = _load_owned_appointment(db, patient_id, appointment_id)
    if appt.status not in (APPT_HOLDING, APPT_CONFIRMED):
        raise Conflict("Cannot attach symptoms to this appointment")
    appt.symptoms = symptoms
    events.record(db, appt.id, events.SYMPTOMS, patient_id)
    db.commit()
    db.refresh(appt)
    return appt


def confirm_appointment(db: Session, patient_id: int, appointment_id: int) -> Appointment:
    """Phase 2: commit a held slot (held → booked), guarded by owner + expiry."""
    appt = _load_owned_appointment(db, patient_id, appointment_id)
    if appt.status == APPT_CONFIRMED:
        return appt  # idempotent
    if appt.status != APPT_HOLDING:
        raise Conflict("Appointment is not in a holdable state")

    from . import payments  # local import: payments does not import booking, but keep this layer light

    payments.ensure_paid_if_required(db, appt)

    now = utcnow()
    res = db.execute(
        update(Slot)
        .where(
            Slot.id == appt.slot_id,
            Slot.appointment_id == appt.id,
            Slot.status == SLOT_HELD,
            Slot.held_by == patient_id,
            Slot.hold_expires_at > now,
        )
        .values(status=SLOT_BOOKED, hold_expires_at=None, version=Slot.version + 1)
    )
    if res.rowcount != 1 or not _move_appointment(
        db, appt.id, expect_status=APPT_HOLDING, expect_slot=appt.slot_id, status=APPT_CONFIRMED
    ):
        db.rollback()
        raise Conflict("Your hold expired — please pick a slot again")

    events.record(db, appt.id, events.CONFIRMED, patient_id)
    db.commit()
    db.refresh(appt)
    bump_doctor_version(appt.doctor_id)
    return appt


def _release_follow_up(db: Session, appt: Appointment) -> None:
    """A cancelled/expired booking returns its follow-up to the pending pool."""
    if appt.follow_up_id is None:
        return
    fu = db.get(FollowUp, appt.follow_up_id)
    if fu is not None and fu.status == FU_BOOKED and fu.booked_appointment_id == appt.id:
        fu.status = FU_PENDING
        fu.booked_appointment_id = None


def cancel_appointment(db: Session, appointment_id: int, *, by_user_id: int, is_admin: bool = False) -> Appointment:
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if not is_admin and appt.patient_id != by_user_id:
        raise Forbidden("Not your appointment")
    if appt.status == APPT_CANCELLED:
        return appt  # idempotent
    if appt.status in (APPT_EXPIRED, APPT_COMPLETED):
        raise Conflict("This appointment can no longer be cancelled")

    status, slot_id = appt.status, appt.slot_id
    late = False
    if status == APPT_CONFIRMED and appt.scheduled_start is not None and not is_admin:
        late = appt.scheduled_start - utcnow() < dt.timedelta(hours=settings.CANCEL_CUTOFF_HOURS)
    # Succeeds only if the appointment is still as we read it, so a stale
    # request cannot release a slot that now belongs to someone else.
    if not _move_appointment(db, appt.id, expect_status=status, expect_slot=slot_id,
                             status=APPT_CANCELLED, slot_id=None,
                             cancelled_by="admin" if is_admin else "patient", late_cancel=late):
        db.rollback()
        db.refresh(appt)
        if appt.status == APPT_CANCELLED:
            return appt
        raise Conflict("This appointment just changed; reload and try again")
    _free_slot(db, slot_id, appt.id)
    _release_follow_up(db, appt)
    events.record(db, appt.id, events.CANCELLED, by_user_id, late=late, slot_id=slot_id)
    db.commit()
    db.refresh(appt)
    bump_doctor_version(appt.doctor_id)
    return appt


def reschedule_appointment(db: Session, patient_id: int, appointment_id: int, new_slot_id: int) -> Appointment:
    appt = _load_owned_appointment(db, patient_id, appointment_id)
    if appt.status not in (APPT_HOLDING, APPT_CONFIRMED):
        raise Conflict("Only active appointments can be rescheduled")

    new_slot = db.get(Slot, new_slot_id)
    if new_slot is None:
        raise NotFound("New slot not found")
    if new_slot.doctor_id != appt.doctor_id:
        raise Conflict("Rescheduling must stay with the same doctor")
    if new_slot.start_time <= utcnow():
        raise Conflict("New slot is in the past")

    status, old_slot_id = appt.status, appt.slot_id
    target_status = SLOT_BOOKED if status == APPT_CONFIRMED else SLOT_HELD

    with slot_lock(new_slot_id) as got_lock:
        if not got_lock:
            raise Conflict("That slot is currently being booked by someone else")
        expires = None if target_status == SLOT_BOOKED else utcnow() + dt.timedelta(minutes=settings.HOLD_MINUTES)
        res = db.execute(
            update(Slot)
            .where(Slot.id == new_slot_id, Slot.status == SLOT_FREE)
            .values(
                status=target_status,
                held_by=patient_id,
                hold_expires_at=expires,
                appointment_id=appt.id,
                version=Slot.version + 1,
            )
        )
        if res.rowcount != 1:
            db.rollback()
            raise Conflict("That slot is no longer available")  # old booking untouched

        # If another request already moved or cancelled this appointment, give
        # the new slot back by rolling the whole transaction back.
        if not _move_appointment(
            db, appt.id, expect_status=status, expect_slot=old_slot_id, slot_id=new_slot_id,
            scheduled_start=new_slot.start_time, scheduled_end=new_slot.end_time,
        ):
            db.rollback()
            raise Conflict("This appointment just changed; reload and try again")
        _free_slot(db, old_slot_id, appt.id)
        events.record(db, appt.id, events.RESCHEDULED, patient_id, old_slot=old_slot_id, new_slot=new_slot_id)
        db.commit()
        db.refresh(appt)

    bump_doctor_version(appt.doctor_id)
    return appt


def expire_stale_holds(db: Session, freed_slots: list[int] | None = None) -> list[int]:
    """Beat job: return expired holds to FREE. Returns affected appointment ids.

    If ``freed_slots`` is given it is filled with the slot ids that became free, so
    the caller can offer them to the waitlist (side effects stay out of this layer).
    """
    now = utcnow()
    stale = db.scalars(
        select(Slot).where(Slot.status == SLOT_HELD, Slot.hold_expires_at < now)
    ).all()
    affected: list[int] = []
    doctor_ids: set[int] = set()
    for slot in stale:
        appt_id = slot.appointment_id
        res = db.execute(
            update(Slot)
            .where(Slot.id == slot.id, Slot.status == SLOT_HELD, Slot.hold_expires_at < now)
            .values(
                status=SLOT_FREE,
                held_by=None,
                hold_expires_at=None,
                appointment_id=None,
                version=Slot.version + 1,
            )
        )
        if res.rowcount == 1 and appt_id:
            if _move_appointment(db, appt_id, expect_status=APPT_HOLDING, expect_slot=slot.id,
                                 status=APPT_EXPIRED, slot_id=None):
                expired = db.get(Appointment, appt_id)
                if expired is not None:
                    _release_follow_up(db, expired)
                events.record(db, appt_id, events.EXPIRED, None, slot_id=slot.id)
                affected.append(appt_id)
            doctor_ids.add(slot.doctor_id)
            if freed_slots is not None:
                freed_slots.append(slot.id)
    db.commit()
    for did in doctor_ids:
        bump_doctor_version(did)
    return affected


# --------------------------------------------------------------------------
# Leave handling
# --------------------------------------------------------------------------
@dataclass
class AffectedAppointment:
    appointment_id: int
    patient_id: int
    patient_email: str
    patient_name: str
    doctor_name: str
    doctor_email: str | None
    start_time: dt.datetime
    event_id_patient: str | None
    event_id_doctor: str | None


def apply_leave(db: Session, doctor_id: int, leave_date: dt.date, reason: str | None) -> list[AffectedAppointment]:
    """Mark a leave day: cancel affected appointments and block the day's slots.

    Idempotent on (doctor_id, leave_date). Returns the affected appointments so
    the caller can enqueue cancellation emails + calendar deletions.
    """
    doctor = db.get(DoctorProfile, doctor_id)
    if doctor is None:
        raise NotFound("Doctor not found")

    # Idempotent leave record.
    if not _is_leave(db, doctor_id, leave_date):
        db.add(DoctorLeave(doctor_id=doctor_id, leave_date=leave_date, reason=reason))
        db.flush()

    start_utc, end_utc = _day_bounds_utc(leave_date)

    # Block first: from here on no new hold can start on this day.
    db.execute(
        update(Slot)
        .where(
            Slot.doctor_id == doctor_id,
            Slot.start_time >= start_utc,
            Slot.start_time < end_utc,
            Slot.status.in_((SLOT_FREE, SLOT_HELD, SLOT_BOOKED)),
        )
        .values(
            status=SLOT_BLOCKED,
            held_by=None,
            hold_expires_at=None,
            appointment_id=None,
            version=Slot.version + 1,
        )
        .execution_options(synchronize_session=False)
    )

    # Then collect and cancel the appointments on that day.
    affected: list[AffectedAppointment] = []
    appts = db.scalars(
        select(Appointment)
        .where(
            Appointment.doctor_id == doctor_id,
            Appointment.scheduled_start >= start_utc,
            Appointment.scheduled_start < end_utc,
            Appointment.status.in_((APPT_HOLDING, APPT_CONFIRMED)),
        )
        .execution_options(populate_existing=True)
    ).all()
    for appt in appts:
        affected.append(
            AffectedAppointment(
                appointment_id=appt.id,
                patient_id=appt.patient_id,
                patient_email=appt.patient.email,
                patient_name=appt.patient.full_name,
                doctor_name=doctor.user.full_name,
                doctor_email=getattr(doctor.user, "email", None),
                start_time=appt.scheduled_start or start_utc,
                event_id_patient=appt.google_event_id_patient,
                event_id_doctor=appt.google_event_id_doctor,
            )
        )
        events.record(db, appt.id, events.LEAVE_CANCELLED, None, slot_id=appt.slot_id, leave_date=leave_date)
        appt.status = APPT_CANCELLED
        appt.cancelled_by = "clinic"
        appt.slot_id = None
        _release_follow_up(db, appt)

    db.commit()
    bump_doctor_version(doctor_id)
    return affected


def remove_leave(db: Session, doctor_id: int, leave_date: dt.date) -> None:
    """Cancel a leave: delete the record and reopen that day's blocked slots.

    Previously-cancelled appointments are NOT restored (patients were notified);
    the slots simply become bookable again.
    """
    db.execute(
        delete(DoctorLeave).where(
            DoctorLeave.doctor_id == doctor_id, DoctorLeave.leave_date == leave_date
        )
    )
    start_utc, end_utc = _day_bounds_utc(leave_date)
    _unblock(db, doctor_id, start_utc, end_utc)
    db.commit()
    bump_doctor_version(doctor_id)


def suggest_alternatives(db: Session, doctor_id: int, after: dt.date, limit: int = 3) -> list[dict]:
    """Nearest free slots after ``after``: first with the same doctor, then with
    other active doctors of the same specialisation. Used so a leave-cancellation
    email can say *where to go next* instead of just "cancelled"."""
    doctor = db.get(DoctorProfile, doctor_id)
    if doctor is None:
        return []
    start_utc, _ = _day_bounds_utc(after + dt.timedelta(days=1))
    # make sure the near future is materialised
    for off in range(1, 8):
        ensure_slots_for_date(db, doctor_id, after + dt.timedelta(days=off))
    out: list[dict] = []
    same = db.scalars(
        select(Slot)
        .where(Slot.doctor_id == doctor_id, Slot.status == SLOT_FREE, Slot.start_time >= start_utc)
        .order_by(Slot.start_time)
        .limit(limit)
    ).all()
    for s in same:
        out.append({"slot_id": s.id, "start_time": s.start_time, "doctor_name": doctor.user.full_name,
                    "specialisation": doctor.specialisation})
    if len(out) < limit:
        others = db.scalars(
            select(DoctorProfile).where(
                DoctorProfile.specialisation == doctor.specialisation,
                DoctorProfile.active.is_(True),
                DoctorProfile.id != doctor_id,
            )
        ).all()
        extra: list[Slot] = []
        for o in others:
            ensure_slots_for_date(db, o.id, max(after, utcnow().astimezone(_clinic_tz()).date()))
            extra += db.scalars(
                select(Slot)
                .where(Slot.doctor_id == o.id, Slot.status == SLOT_FREE, Slot.start_time > utcnow())
                .order_by(Slot.start_time)
                .limit(limit)
            ).all()
        for s in sorted(extra, key=lambda x: x.start_time)[: limit - len(out)]:
            d = db.get(DoctorProfile, s.doctor_id)
            out.append({"slot_id": s.id, "start_time": s.start_time, "doctor_name": d.user.full_name,
                        "specialisation": d.specialisation})
    return out


def _covered(db: Session, doctor_id: int, slot: Slot) -> bool:
    """Is this slot still inside a leave day or a partial block?"""
    local_day = slot.start_time.astimezone(_clinic_tz()).date()
    if _is_leave(db, doctor_id, local_day):
        return True
    for b in db.scalars(
        select(DoctorBlock).where(DoctorBlock.doctor_id == doctor_id, DoctorBlock.block_date == local_day)
    ).all():
        tz = _clinic_tz()
        b0 = dt.datetime.combine(local_day, b.start_time).replace(tzinfo=tz)
        b1 = dt.datetime.combine(local_day, b.end_time).replace(tzinfo=tz)
        if slot.start_time < b1 and slot.end_time > b0:
            return True
    return False


def _unblock(db: Session, doctor_id: int, start_utc: dt.datetime, end_utc: dt.datetime) -> list[int]:
    """Reopen blocked slots in a window unless a leave day / block still covers them."""
    freed: list[int] = []
    slots = db.scalars(
        select(Slot).where(
            Slot.doctor_id == doctor_id, Slot.status == SLOT_BLOCKED,
            Slot.start_time < end_utc, Slot.end_time > start_utc,
        )
    ).all()
    for s in slots:
        if not _covered(db, doctor_id, s):
            s.status = SLOT_FREE
            s.version += 1
            freed.append(s.id)
    return freed


def apply_block(
    db: Session, doctor_id: int, d: dt.date, start: dt.time, end: dt.time, reason: str | None
) -> list[AffectedAppointment]:
    """Partial-day absence: cancel overlapping appointments and block the window."""
    if end <= start:
        raise BadRequest("end_time must be after start_time")
    doctor = db.get(DoctorProfile, doctor_id)
    if doctor is None:
        raise NotFound("Doctor not found")
    existing = db.scalar(
        select(DoctorBlock.id).where(
            DoctorBlock.doctor_id == doctor_id, DoctorBlock.block_date == d,
            DoctorBlock.start_time == start, DoctorBlock.end_time == end,
        )
    )
    if existing is None:
        db.add(DoctorBlock(doctor_id=doctor_id, block_date=d, start_time=start, end_time=end, reason=reason))
        db.flush()
    tz = _clinic_tz()
    w0 = dt.datetime.combine(d, start).replace(tzinfo=tz).astimezone(UTC)
    w1 = dt.datetime.combine(d, end).replace(tzinfo=tz).astimezone(UTC)

    affected: list[AffectedAppointment] = []
    appts = db.scalars(
        select(Appointment)
        .join(Slot, Appointment.slot_id == Slot.id)
        .where(
            Slot.doctor_id == doctor_id, Slot.start_time < w1, Slot.end_time > w0,
            Appointment.status.in_((APPT_HOLDING, APPT_CONFIRMED)),
        )
    ).all()
    for appt in appts:
        affected.append(
            AffectedAppointment(
                appointment_id=appt.id, patient_id=appt.patient_id, patient_email=appt.patient.email,
                patient_name=appt.patient.full_name, doctor_name=doctor.user.full_name,
                doctor_email=getattr(doctor.user, "email", None),
                start_time=appt.scheduled_start or w0,
                event_id_patient=appt.google_event_id_patient, event_id_doctor=appt.google_event_id_doctor,
            )
        )
        events.record(db, appt.id, events.LEAVE_CANCELLED, None, slot_id=appt.slot_id, block=str(d))
        appt.status = APPT_CANCELLED
        appt.cancelled_by = "clinic"
        appt.slot_id = None
        _release_follow_up(db, appt)
    db.execute(
        update(Slot)
        .where(
            Slot.doctor_id == doctor_id, Slot.start_time < w1, Slot.end_time > w0,
            Slot.status.in_((SLOT_FREE, SLOT_HELD, SLOT_BOOKED)),
        )
        .values(status=SLOT_BLOCKED, held_by=None, hold_expires_at=None, appointment_id=None,
                version=Slot.version + 1)
    )
    db.commit()
    bump_doctor_version(doctor_id)
    return affected


def remove_block(db: Session, doctor_id: int, block_id: int) -> list[int]:
    b = db.get(DoctorBlock, block_id)
    if b is None or b.doctor_id != doctor_id:
        raise NotFound("Block not found")
    tz = _clinic_tz()
    w0 = dt.datetime.combine(b.block_date, b.start_time).replace(tzinfo=tz).astimezone(UTC)
    w1 = dt.datetime.combine(b.block_date, b.end_time).replace(tzinfo=tz).astimezone(UTC)
    db.delete(b)
    db.flush()
    freed = _unblock(db, doctor_id, w0, w1)
    db.commit()
    bump_doctor_version(doctor_id)
    return freed


# --------------------------------------------------------------------------
# Front-desk / doctor operations: check-in and no-show
# --------------------------------------------------------------------------
def check_in(db: Session, appointment_id: int, actor_id: int) -> Appointment:
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.status != APPT_CONFIRMED:
        raise Conflict("Only confirmed appointments can be checked in")
    if appt.checked_in_at is None:
        appt.checked_in_at = utcnow()
        events.record(db, appt.id, events.CHECKED_IN, actor_id)
        db.commit()
        db.refresh(appt)
    return appt


def mark_no_show(db: Session, appointment_id: int, actor_id: int) -> Appointment:
    """Confirmed + not checked in + the visit time has passed -> no-show."""
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.status != APPT_CONFIRMED:
        raise Conflict("Only confirmed appointments can be marked no-show")
    if appt.checked_in_at is not None:
        raise Conflict("The patient has already checked in")
    earliest = (appt.scheduled_start or utcnow()) + dt.timedelta(minutes=settings.NO_SHOW_GRACE_MINUTES)
    if utcnow() < earliest:
        raise Conflict("Too early to mark a no-show; wait until the grace period after the start time")
    res = db.execute(
        update(Appointment)
        .where(Appointment.id == appt.id, Appointment.status == APPT_CONFIRMED)
        .values(status=APPT_NO_SHOW)
    )
    if res.rowcount != 1:
        db.rollback()
        raise Conflict("Appointment state changed; reload and retry")
    profile = db.scalar(select(PatientProfile).where(PatientProfile.user_id == appt.patient_id))
    if profile is None:
        profile = PatientProfile(user_id=appt.patient_id, no_show_count=0)
        db.add(profile)
    profile.no_show_count = (profile.no_show_count or 0) + 1
    _release_follow_up(db, appt)
    events.record(db, appt.id, events.NO_SHOW, actor_id)
    db.commit()
    db.refresh(appt)
    return appt


# --------------------------------------------------------------------------
# Internal helpers
# --------------------------------------------------------------------------
def _free_slot(db: Session, slot_id: int | None, appointment_id: int) -> None:
    """Release a slot only if this appointment is still the one occupying it."""
    if slot_id is None:
        return
    db.execute(
        update(Slot)
        .where(Slot.id == slot_id, Slot.appointment_id == appointment_id)
        .values(
            status=SLOT_FREE,
            held_by=None,
            hold_expires_at=None,
            appointment_id=None,
            version=Slot.version + 1,
        )
        .execution_options(synchronize_session=False)
    )


def _move_appointment(db: Session, appointment_id: int, *, expect_status: str,
                      expect_slot: int | None, **values) -> bool:
    """Compare-and-swap on the appointment row. False if someone changed it first."""
    slot_matches = Appointment.slot_id.is_(None) if expect_slot is None else Appointment.slot_id == expect_slot
    res = db.execute(
        update(Appointment)
        .where(Appointment.id == appointment_id, Appointment.status == expect_status, slot_matches)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return res.rowcount == 1


def _load_owned_appointment(db: Session, patient_id: int, appointment_id: int) -> Appointment:
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.patient_id != patient_id:
        raise Forbidden("Not your appointment")
    return appt
