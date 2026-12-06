"""Medication-reminder generation from a prescription's frequency text.

Frequency is free text a doctor typed ("twice daily", "every 8 hours",
"1-0-1", "PRN"). We normalise it to a set of clinic-local dose times, then
materialise ``medication_reminders`` rows over a bounded horizon. Generation is
idempotent via the unique ``(prescription_id, scheduled_at)`` constraint, so
re-running never duplicates. Unparseable frequency falls back to once-daily and
is flagged (never crashes the visit-completion flow).
"""
from __future__ import annotations

import datetime as dt
import logging
import re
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
# Morning / afternoon / night for Indian "M-A-N" notation (e.g. 1-0-1).
_MAN_TIMES = [dt.time(8, 0), dt.time(14, 0), dt.time(20, 0)]


def _interval_times(hours: int) -> list[dt.time]:
    """Waking-hours dose times for an 'every N hours' schedule."""
    out: list[dt.time] = []
    h = 8
    while h <= 22:
        out.append(dt.time(h % 24, 0))
        h += hours
    return out or [dt.time(9, 0)]


def parse_frequency(text: str | None) -> tuple[list[dt.time], bool]:
    """Return (dose_times, parsed_ok).

    ``dose_times`` is empty for PRN / as-needed (no scheduled reminders).
    ``parsed_ok`` is False when we couldn't interpret the text and fell back.
    """
    if not text or not text.strip():
        return _DOSE_TIMES[1], True
    t = text.strip().lower()

    if "prn" in t or "as need" in t or "as required" in t or "when required" in t:
        return [], True

    # Indian morning-afternoon-night notation: 1-0-1, 1-1-1, 0-0-1, 1/0/1 ...
    m = re.fullmatch(r"\s*(\d)\s*[-/]\s*(\d)\s*[-/]\s*(\d)\s*", t)
    if m:
        parts = [int(x) for x in m.groups()]
        times = [_MAN_TIMES[i] for i, p in enumerate(parts) if p > 0]
        return (times or _DOSE_TIMES[1]), True

    # "every N hours" / "q8h" / "q 8 h"
    m = re.search(r"every\s+(\d+)\s*(?:hours?|hrs?|h)\b", t) or re.search(r"\bq\s*(\d+)\s*h\b", t)
    if m:
        n = max(1, min(24, int(m.group(1))))
        return _interval_times(n), True

    # Whole-word matches only: a bare substring test made "od" fire inside
    # "food"/"mod" and "bd" inside unrelated words.
    def has(*words: str) -> bool:
        return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) for w in words)

    if has("four times", "4 times", "4x", "qid", "qds"):
        return _DOSE_TIMES[4], True
    if has("three times", "thrice", "3 times", "3x", "tid", "tds"):
        return _DOSE_TIMES[3], True
    if has("twice", "two times", "2 times", "2x", "bid", "bd"):
        return _DOSE_TIMES[2], True
    if has("at night", "bedtime", "nightly", "hs", "nocte", "every night"):
        return [dt.time(21, 0)], True
    if has("in the morning", "every morning", "morning", "mane"):
        return [dt.time(9, 0)], True
    if has("once", "one time", "1 time", "1x", "daily", "od", "qd", "every day", "once a day"):
        return _DOSE_TIMES[1], True

    # Unparseable — safe default, flagged.
    logger.info("unparseable medication frequency %r; defaulting to once daily", text)
    return _DOSE_TIMES[1], False


def times_per_day(text: str | None) -> int:
    times, _ = parse_frequency(text)
    return len(times)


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
    """Materialise reminder rows for a prescription. Returns count created.

    ``commit=False`` only flushes, so visit completion can be one transaction."""
    times, _ok = parse_frequency(prescription.frequency)
    if not times:  # PRN — nothing scheduled
        return 0
    from ..models import PatientProfile

    prof = db.scalar(select(PatientProfile).where(PatientProfile.user_id == prescription.patient_id))
    if prof is not None and prof.dose_prefs_json:
        import json as _json

        try:
            times = apply_dose_prefs(times, _json.loads(prof.dose_prefs_json))
        except ValueError:
            pass

    tz = ZoneInfo(settings.CLINIC_TZ)
    now = utcnow()
    # Rolling window: [max(start, today), +30 days), bounded by the course end.
    # Re-running (the daily extend task) therefore materialises the next stretch of
    # a long course instead of stopping at 30 days from the start date.
    today = now.astimezone(tz).date()
    course_end = prescription.start_date + dt.timedelta(days=prescription.duration_days)
    first = max(prescription.start_date, today)
    last = min(course_end, first + dt.timedelta(days=REMINDER_HORIZON_DAYS))

    candidates: list[dt.datetime] = []
    d = first
    while d < last:
        for tm in times:
            when = dt.datetime.combine(d, tm, tzinfo=tz).astimezone(UTC)
            if when > now:
                candidates.append(when)
        d += dt.timedelta(days=1)

    if not candidates:
        return 0

    existing = set(
        db.scalars(
            select(MedicationReminder.scheduled_at).where(
                MedicationReminder.prescription_id == prescription.id
            )
        ).all()
    )
    created = 0
    for when in candidates:
        if when in existing:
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
    return created
