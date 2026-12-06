"""Diagnosis coding (ICD-10): validation at visit completion and read helpers."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import UnprocessableEntity
from ..models import Appointment, Diagnosis, IcdCode

_CODE = re.compile(r"^[A-Z]\d{2}(\.\d{1,4})?$")


def prepare(db: Session, items: list) -> list[dict]:
    """Validate codes and resolve their titles (before anything is written).

    A well-formed code that is not in the loaded list is accepted *only* with a
    title supplied by the doctor, so a partial ICD list never blocks care."""
    out: list[dict] = []
    seen: set[str] = set()
    for it in items:
        code = (it.code or "").strip().upper()
        if re.fullmatch(r"[A-Z]\d{3,5}", code):
            code = code[:3] + "." + code[3:]
        if not _CODE.match(code):
            raise UnprocessableEntity(f"'{it.code}' is not a valid ICD-10 code (expected e.g. J06.9)")
        if code in seen:
            continue
        seen.add(code)
        row = db.get(IcdCode, code)
        title = (it.title or "").strip() or (row.title if row else "")
        if not title:
            raise UnprocessableEntity(
                f"{code} is not in the loaded ICD list; add a short title for it (or import the full list)"
            )
        out.append({"code": code, "title": title[:255], "primary": bool(it.primary)})
    if out and not any(d["primary"] for d in out):
        out[0]["primary"] = True
    elif sum(d["primary"] for d in out) > 1:
        first = True
        for d in out:
            if d["primary"] and not first:
                d["primary"] = False
            first = first and not d["primary"]
    return out


def save(db: Session, appt: Appointment, actor_id: int | None, prepared: list[dict]) -> None:
    for d in prepared:
        db.add(Diagnosis(appointment_id=appt.id, patient_id=appt.patient_id, code=d["code"], title=d["title"],
                         is_primary=d["primary"], recorded_by_id=actor_id))


def for_appointment(db: Session, appointment_id: int) -> list[dict]:
    rows = db.scalars(
        select(Diagnosis).where(Diagnosis.appointment_id == appointment_id)
        .order_by(Diagnosis.is_primary.desc(), Diagnosis.id)
    ).all()
    return [{"code": r.code, "title": r.title, "primary": r.is_primary} for r in rows]


def as_text(prepared: list[dict]) -> str:
    return "; ".join(f"{d['title']} ({d['code']})" for d in prepared)
