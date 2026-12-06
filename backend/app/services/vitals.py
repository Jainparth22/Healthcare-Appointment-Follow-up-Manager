"""Vitals: plausibility-checked entry, severity flags and critical-value alerts.

Thresholds are widely used *adult* reference limits (e.g. hypertensive crisis
>=180/120, SpO2 <90%, fever >=38 C) and are advisory. For patients under 18 only
temperature, SpO2 and glucose are flagged - paediatric pulse / respiratory rate /
blood-pressure ranges depend on age and are not guessed here.
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Appointment, Vitals
from . import events, health_context

FIELDS = ("bp_systolic", "bp_diastolic", "pulse", "temperature_c", "spo2", "resp_rate",
          "weight_kg", "height_cm", "glucose_mg_dl")

_RANK = {"normal": 0, "abnormal": 1, "critical": 2}


def bmi(weight_kg: float | None, height_cm: float | None) -> float | None:
    if not weight_kg or not height_cm:
        return None
    return round(weight_kg / ((height_cm / 100) ** 2), 1)


def evaluate(v: dict, age: int | None) -> tuple[str, list[dict]]:
    """Return (overall severity, flags). Only measured values are judged."""
    flags: list[dict] = []
    adult = age is None or age >= 18

    def flag(name: str, level: str, msg: str) -> None:
        flags.append({"name": name, "level": level, "message": msg})

    t, o2, g = v.get("temperature_c"), v.get("spo2"), v.get("glucose_mg_dl")
    if t is not None:
        if t >= 40 or t < 35:
            flag("temperature", "critical", f"Temperature {t:g} C is dangerously {'high' if t >= 40 else 'low'}")
        elif t >= 38:
            flag("temperature", "abnormal", f"Fever ({t:g} C)")
    if o2 is not None:
        if o2 < 90:
            flag("spo2", "critical", f"SpO2 {o2}% is critically low (<90%)")
        elif o2 < 95:
            flag("spo2", "abnormal", f"SpO2 {o2}% is below normal (<95%)")
    if g is not None:
        if g > 400 or g < 54:
            flag("glucose", "critical", f"Glucose {g} mg/dL is {'dangerously high' if g > 400 else 'dangerously low'}")
        elif g > 200 or g < 70:
            flag("glucose", "abnormal", f"Glucose {g} mg/dL is {'high' if g > 200 else 'low'}")

    if adult:
        s, d = v.get("bp_systolic"), v.get("bp_diastolic")
        if s is not None and d is not None:
            if s >= 180 or d >= 120:
                flag("bp", "critical", f"BP {s}/{d} is in the hypertensive-crisis range (>=180/120)")
            elif s < 80:
                flag("bp", "critical", f"BP {s}/{d}: severe hypotension (systolic <80)")
            elif s >= 140 or d >= 90:
                flag("bp", "abnormal", f"BP {s}/{d} is high (>=140/90)")
            elif s < 90 or d < 60:
                flag("bp", "abnormal", f"BP {s}/{d} is low")
        p = v.get("pulse")
        if p is not None:
            if p > 130 or p < 40:
                flag("pulse", "critical", f"Pulse {p}/min is {'very fast' if p > 130 else 'very slow'}")
            elif p > 100 or p < 50:
                flag("pulse", "abnormal", f"Pulse {p}/min is {'fast' if p > 100 else 'slow'}")
        rr = v.get("resp_rate")
        if rr is not None:
            if rr > 30 or rr < 8:
                flag("resp_rate", "critical", f"Respiratory rate {rr}/min is {'very fast' if rr > 30 else 'very slow'}")
            elif rr > 20 or rr < 12:
                flag("resp_rate", "abnormal", f"Respiratory rate {rr}/min is {'fast' if rr > 20 else 'slow'}")
        b = bmi(v.get("weight_kg"), v.get("height_cm"))
        if b is not None and (b < 18.5 or b >= 30):
            flag("bmi", "abnormal", f"BMI {b} ({'underweight' if b < 18.5 else 'obesity range'})")

    worst = max((f["level"] for f in flags), key=lambda l: _RANK[l], default="normal")
    return worst, flags


def record(db: Session, appt: Appointment, actor, values: dict, *, source: str) -> Vitals:
    ctx = health_context.subject_context(db, appt)
    clean = {k: values[k] for k in FIELDS if values.get(k) is not None}
    severity, flags = evaluate(clean, ctx.get("age"))
    row = Vitals(
        appointment_id=appt.id, patient_id=appt.patient_id, recorded_by_id=getattr(actor, "id", None),
        source=source, notes=(values.get("notes") or None), severity=severity, flags_json=json.dumps(flags), **clean,
    )
    db.add(row)
    db.flush()
    events.record(db, appt.id, "vitals_recorded", getattr(actor, "id", None), severity=severity, source=source)
    return row


def to_dict(v: Vitals) -> dict:
    return {
        "id": v.id, "appointment_id": v.appointment_id, "source": v.source,
        "recorded_at": v.recorded_at.isoformat(),
        **{f: getattr(v, f) for f in FIELDS},
        "bmi": bmi(v.weight_kg, v.height_cm), "notes": v.notes, "severity": v.severity,
        "flags": json.loads(v.flags_json) if v.flags_json else [],
    }


def for_appointment(db: Session, appointment_id: int) -> list[Vitals]:
    return list(db.scalars(
        select(Vitals).where(Vitals.appointment_id == appointment_id).order_by(Vitals.recorded_at.desc(), Vitals.id.desc())
    ).all())


def latest_for_patient(db: Session, patient_id: int, exclude_appointment: int | None = None) -> Vitals | None:
    q = select(Vitals).where(Vitals.patient_id == patient_id)
    if exclude_appointment is not None:
        q = q.where(Vitals.appointment_id != exclude_appointment)
    return db.scalars(q.order_by(Vitals.recorded_at.desc(), Vitals.id.desc())).first()


def alert_doctor_if_critical(appt: Appointment, v: Vitals) -> None:
    """Critical readings taken by staff / reported by the patient reach the doctor now."""
    if v.severity != "critical":
        return
    from ..config import settings
    from .email import enqueue_email

    doc = appt.doctor.user
    flags = [f["message"] for f in json.loads(v.flags_json or "[]") if f["level"] == "critical"]
    enqueue_email(
        to_email=doc.email,
        subject=f"CRITICAL vitals: {appt.patient.full_name}",
        text=(f"Hi Dr. {doc.full_name},\n\n{appt.patient.full_name} has critical vitals "
              f"({'reported by the patient' if v.source == 'patient' else 'recorded at the clinic'}):\n  - "
              + "\n  - ".join(flags) + f"\n\nOpen {settings.BASE_URL}/doctor\n\n- {settings.EMAIL_FROM_NAME}"),
        kind="critical_vitals",
        dedupe_key=f"vitals:{v.id}:critical",
        related_appointment_id=appt.id,
    )
