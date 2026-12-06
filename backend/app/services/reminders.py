"""Medication-reminder generation from a prescription's frequency text.

Frequency is free text a doctor typed ("twice daily", "every 8 hours",
"1-0-1", "once a week", "PRN"). Only text that is fully recognised schedules
reminders; anything else schedules none and is reported to the doctor.
Reminders are created up to 30 days ahead and extended daily. Generation is
idempotent via the unique ``(prescription_id, scheduled_at)`` constraint.
"""
from __future__ import annotations

import datetime as dt
import dataclasses
import logging
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import utcnow
from ..models import REMINDER_PENDING, MedicationReminder, Prescription

logger = logging.getLogger(__name__)
UTC = dt.timezone.utc

# Bound how far ahead we pre-create reminder rows (a Beat job can extend later).
REMINDER_HORIZON_DAYS = 30

# Standard clinic dose times per doses-per-day.
_DOSE_TIMES: dict[int, list[dt.time]] = {
    1: [dt.time(9, 0)],
    2: [dt.time(9, 0), dt.time(21, 0)],
    3: [dt.time(8, 0), dt.time(14, 0), dt.time(20, 0)],
    4: [dt.time(8, 0), dt.time(12, 0), dt.time(16, 0), dt.time(20, 0)],
}
# Morning / afternoon / night for "M-A-N" notation (e.g. 1-0-1), and the four-part form.
_MAN_TIMES = [dt.time(8, 0), dt.time(14, 0), dt.time(20, 0)]
_FOUR_TIMES = [dt.time(8, 0), dt.time(13, 0), dt.time(17, 0), dt.time(21, 0)]
_NIGHT = dt.time(21, 0)


@dataclass(frozen=True)
class Schedule:
    times: tuple = ()        # clinic-local dose times on a dosing day
    every_days: int = 1      # 1 = daily, 7 = weekly
    understood: bool = True  # False: no reminders, and the doctor is told


NOT_UNDERSTOOD = Schedule(understood=False)

# Wording that does not change how often a dose is taken.
_IGNORABLE = re.compile(
    r"\b(?:(?:after|before|with) (?:food|meals?|breakfast|lunch|dinner)|orally|by mouth|for \d+ (?:days?|weeks?))\b")
_NIGHT_WORDS = re.compile(r"\b(?:at night|at bedtime|nightly|hs)\b")
_MORNING_WORDS = re.compile(r"\bin the morning\b")
_PER_DAY = r"(?: a day| daily| per day)?"
_DAILY = {
    1: rf"daily|every day|od|qd|(?:once|one time|1 time|1x){_PER_DAY}",
    2: rf"bd|bid|(?:twice|two times|2 times|2x){_PER_DAY}",
    3: rf"tds|tid|(?:thrice|three times|3 times|3x){_PER_DAY}",
    4: rf"qid|qds|(?:four times|4 times|4x){_PER_DAY}",
}


def _interval_times(hours: int) -> list[dt.time]:
    """Waking-hours dose times for an 'every N hours' schedule."""
    out: list[dt.time] = []
    h = 8
    while h <= 22:
        out.append(dt.time(h % 24, 0))
        h += hours
    return out or [dt.time(9, 0)]


def parse_schedule(text: str | None) -> Schedule:
    """
    Read a frequency a doctor typed. The whole text must be recognised: a wrong
    reminder is worse than none, so anything unfamiliar ("twice a week",
    "monthly", a taper) schedules nothing.
    """
    t = " ".join((text or "").lower().replace(".", "").replace(",", " ").split())
    if not t:
        return NOT_UNDERSTOOD
    if re.search(r"\b(?:prn|sos)\b|as need|as required|when required", t):
        return Schedule()

    t = " ".join(_IGNORABLE.sub(" ", t).split())
    at = None
    if _NIGHT_WORDS.search(t):
        at, t = _NIGHT, " ".join(_NIGHT_WORDS.sub(" ", t).split())
    elif _MORNING_WORDS.search(t):
        at, t = _DOSE_TIMES[1][0], " ".join(_MORNING_WORDS.sub(" ", t).split())
    once = (at or _DOSE_TIMES[1][0],)
    if not t:
        return Schedule(once) if at else NOT_UNDERSTOOD

    parts = re.fullmatch(r"([0-9]) ?[-/] ?([0-9]) ?[-/] ?([0-9])(?: ?[-/] ?([0-9]))?", t)
    if parts:
        doses = [int(x) for x in parts.groups() if x is not None]
        slots = _FOUR_TIMES if len(doses) == 4 else _MAN_TIMES
        times = tuple(slot for slot, dose in zip(slots, doses) if dose)
        return Schedule(times) if times else NOT_UNDERSTOOD

    for count, pattern in _DAILY.items():
        if re.fullmatch(pattern, t):
            if count == 1:
                return Schedule(once)
            return Schedule(tuple(_DOSE_TIMES[count])) if at is None else NOT_UNDERSTOOD

    if re.fullmatch(r"(?:once )?weekly|once (?:a|per|every) week|every week", t):
        return Schedule(once, every_days=7)
    if re.fullmatch(r"every other day|(?:on )?alternate days?", t):
        return Schedule(once, every_days=2)
    found = re.fullmatch(r"every (\d{1,2}) (days?|weeks?)", t)
    if found and int(found.group(1)) > 0:
        days = int(found.group(1)) * (7 if found.group(2).startswith("week") else 1)
        return Schedule(once, every_days=days)

    found = re.fullmatch(r"(?:every (\d{1,2}) ?(?:hours?|hrs?|h)|q ?(\d{1,2}) ?h)", t)
    if found:
        hours = int(found.group(1) or found.group(2))
        if hours >= 24:
            return Schedule(once, every_days=hours // 24) if hours % 24 == 0 else NOT_UNDERSTOOD
        return Schedule(tuple(_interval_times(hours))) if hours > 0 else NOT_UNDERSTOOD

    logger.info("medication frequency not understood: %r; no reminders scheduled", text)
    return NOT_UNDERSTOOD


def parse_frequency(text: str | None) -> tuple[list[dt.time], bool]:
    """(dose times, understood) view of ``parse_schedule`` for callers that only need times."""
    schedule = parse_schedule(text)
    return list(schedule.times), schedule.understood


SLOT_NAMES = ("morning", "afternoon", "evening", "night")


def _slot_of(t: dt.time) -> str:
    h = t.hour
    return "morning" if h < 11 else "afternoon" if h < 16 else "evening" if h < 19 else "night"


def apply_dose_prefs(times: list[dt.time], prefs: dict[str, str] | None) -> list[dt.time]:
    """Shift the clinic-default dose times onto the patient's own routine
    (e.g. "morning": "06:30" for a night-shift worker). Only applied when every
    default time maps to a distinct part of the day; interval schedules
    ("every 6 hours") keep their clinical spacing."""
    if not prefs or not times:
        return times
    slots = [_slot_of(t) for t in times]
    if len(set(slots)) != len(slots):
        return times
    out: list[dt.time] = []
    for t, sl in zip(times, slots):
        raw = prefs.get(sl)
        try:
            h, m = (int(x) for x in raw.split(":")) if raw else (t.hour, t.minute)
            out.append(dt.time(h, m))
        except (ValueError, AttributeError):
            out.append(t)
    return sorted(out)


def generate_reminders(db: Session, prescription: Prescription, *, commit: bool = True) -> int:
    """
    Create reminder rows for the next REMINDER_HORIZON_DAYS of a prescription.
    Safe to run again: the daily extension job uses it to move the window on.
    ``commit=False`` only flushes, so visit completion can be one transaction.
    """
    schedule = parse_schedule(prescription.frequency)
    if not schedule.times:
        return 0
    from ..models import PatientProfile

    prof = db.scalar(select(PatientProfile).where(PatientProfile.user_id == prescription.patient_id))
    if prof is not None and prof.dose_prefs_json:
        import json as _json

        try:
            schedule = dataclasses.replace(
                schedule, times=tuple(apply_dose_prefs(list(schedule.times), _json.loads(prof.dose_prefs_json))))
        except ValueError:
            pass

    tz = ZoneInfo(settings.CLINIC_TZ)
    now = utcnow()
    today = now.astimezone(tz).date()
    start = prescription.start_date
    end = min(start + dt.timedelta(days=prescription.duration_days),
              today + dt.timedelta(days=REMINDER_HORIZON_DAYS))

    existing = set(
        db.scalars(
            select(MedicationReminder.scheduled_at).where(
                MedicationReminder.prescription_id == prescription.id
            )
        ).all()
    )
    created = 0
    for offset in range(0, max((end - start).days, 0), schedule.every_days):
        day = start + dt.timedelta(days=offset)
        for tm in schedule.times:
            when = dt.datetime.combine(day, tm, tzinfo=tz).astimezone(UTC)
            if when <= now or when in existing:
                continue
            db.add(
                MedicationReminder(
                    prescription_id=prescription.id,
                    patient_id=prescription.patient_id,
                    scheduled_at=when,
                    status=REMINDER_PENDING,
                )
            )
            created += 1

    if not commit:
        db.flush()
        return created
    try:
        db.commit()
    except IntegrityError:  # concurrent generation raced us — safe to ignore
        db.rollback()
        return 0
    return created


def extend_reminders(db: Session) -> int:
    """Daily job: schedule further doses for prescriptions longer than the window."""
    today = utcnow().astimezone(ZoneInfo(settings.CLINIC_TZ)).date()
    total = 0
    for prescription in db.scalars(select(Prescription)).all():
        if prescription.start_date + dt.timedelta(days=prescription.duration_days) > today:
            total += generate_reminders(db, prescription)
    return total
