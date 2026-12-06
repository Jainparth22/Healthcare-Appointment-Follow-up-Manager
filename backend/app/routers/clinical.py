"""Clinical reference + records: drug / ICD search, vitals, reference-data admin."""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..database import get_db
from ..errors import BadRequest, Conflict, Forbidden, NotFound
from ..models import (
    APPT_CONFIRMED,
    APPT_HOLDING,
    ROLE_ADMIN,
    ROLE_DOCTOR,
    ROLE_PATIENT,
    ROLE_STAFF,
    Appointment,
    Drug,
    DrugInteraction,
    IcdCode,
    User,
    Vitals,
)
from ..security import require_role, verify_csrf_header
from ..services import drugdb, events, vitals as vsvc

router = APIRouter(prefix="/api", tags=["clinical"])
_CLINIC = (ROLE_DOCTOR, ROLE_ADMIN, ROLE_STAFF)


# ---------------------------------------------------------------- search
@router.get("/reference/drugs")
def drug_search(
    q: str = Query(min_length=1, max_length=80),
    _u: User = Depends(require_role(*_CLINIC)),
    db: Session = Depends(get_db),
):
    return drugdb.search_drugs(db, q)


@router.get("/reference/icd")
def icd_search(
    q: str = Query(min_length=1, max_length=80),
    _u: User = Depends(require_role(ROLE_DOCTOR, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    return drugdb.search_icd(db, q)


# ---------------------------------------------------------------- vitals
class VitalsIn(BaseModel):
    bp_systolic: int | None = Field(default=None, ge=50, le=260)
    bp_diastolic: int | None = Field(default=None, ge=30, le=160)
    pulse: int | None = Field(default=None, ge=20, le=250)
    temperature_c: float | None = Field(default=None, ge=30, le=45)
    spo2: int | None = Field(default=None, ge=50, le=100)
    resp_rate: int | None = Field(default=None, ge=4, le=70)
    weight_kg: float | None = Field(default=None, ge=0.3, le=400)
    height_cm: float | None = Field(default=None, ge=30, le=250)
    glucose_mg_dl: int | None = Field(default=None, ge=20, le=800)
    notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _coherent(self):
        vals = [getattr(self, f) for f in vsvc.FIELDS]
        if all(v is None for v in vals):
            raise ValueError("Enter at least one measurement")
        if (self.bp_systolic is None) != (self.bp_diastolic is None):
            raise ValueError("Blood pressure needs both systolic and diastolic")
        if self.bp_systolic is not None and self.bp_diastolic >= self.bp_systolic:
            raise ValueError("Diastolic must be lower than systolic")
        return self


def _clinic_appt(db: Session, user: User, appointment_id: int) -> Appointment:
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if user.role == ROLE_DOCTOR and not (user.doctor_profile and user.doctor_profile.id == appt.doctor_id):
        raise Forbidden("Not your appointment")
    return appt


@router.post("/visits/appointments/{appointment_id}/vitals", status_code=201)
def record_vitals(
    appointment_id: int,
    payload: VitalsIn,
    request: Request,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(*_CLINIC)),
    db: Session = Depends(get_db),
):
    appt = _clinic_appt(db, user, appointment_id)
    if appt.status != APPT_CONFIRMED:
        raise Conflict("Vitals can be recorded for a confirmed appointment (before the visit is completed)")
    v = vsvc.record(db, appt, user, payload.model_dump(), source="clinic")
    events.audit(db, actor=user, action="record_vitals", resource="vitals", resource_id=v.id,
                 patient_id=appt.patient_id, ip=request.client.host if request.client else None)
    db.commit()
    vsvc.alert_doctor_if_critical(appt, v)
    return vsvc.to_dict(v)


@router.get("/visits/appointments/{appointment_id}/vitals")
def list_vitals(
    appointment_id: int,
    user: User = Depends(require_role(*_CLINIC)),
    db: Session = Depends(get_db),
):
    appt = _clinic_appt(db, user, appointment_id)
    return [vsvc.to_dict(v) for v in vsvc.for_appointment(db, appt.id)]


@router.post("/appointments/{appointment_id}/vitals", status_code=201)
def self_report_vitals(
    appointment_id: int,
    payload: VitalsIn,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    """Home readings (BP cuff, thermometer, oximeter) before a visit; labelled as patient-reported."""
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    if appt.patient_id != patient.id:
        raise Forbidden("Not your appointment")
    if appt.status not in (APPT_HOLDING, APPT_CONFIRMED):
        raise Conflict("You can add readings to an upcoming appointment")
    own = [v for v in vsvc.for_appointment(db, appt.id) if v.source == "patient"]
    if len(own) >= 10:
        raise Conflict("Too many self-reported readings for this appointment")
    v = vsvc.record(db, appt, patient, payload.model_dump(), source="patient")
    db.commit()
    vsvc.alert_doctor_if_critical(appt, v)
    body = vsvc.to_dict(v)
    if v.severity == "critical":
        body["advice"] = "One or more readings are in a dangerous range. Seek urgent medical care now."
    return body


@router.get("/profile/vitals")
def my_vitals(
    limit: int = Query(default=30, ge=1, le=200),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    """The patient's own readings over time (for charts / trends)."""
    rows = db.scalars(
        select(Vitals).join(Appointment, Appointment.id == Vitals.appointment_id)
        .where(Vitals.patient_id == patient.id, Appointment.dependent_id.is_(None))
        .order_by(Vitals.recorded_at.desc(), Vitals.id.desc()).limit(limit)
    ).all()
    return [vsvc.to_dict(v) for v in reversed(rows)]


# ------------------------------------------------- reference data admin
admin = APIRouter(prefix="/api/admin/reference", tags=["reference-admin"],
                  dependencies=[Depends(require_role(ROLE_ADMIN))])
_MAX_CSV = 5 * 1024 * 1024


async def _read_csv(file: UploadFile) -> str:
    raw = await file.read(_MAX_CSV + 1)
    if len(raw) > _MAX_CSV:
        raise BadRequest("CSV is larger than 5 MB")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BadRequest("CSV must be UTF-8") from None


@admin.get("/summary")
def reference_summary(db: Session = Depends(get_db)):
    def count(model, *where):
        return db.scalar(select(func.count()).select_from(model).where(*where)) or 0

    return {
        "drugs": count(Drug, Drug.active.is_(True)),
        "drugs_by_source": dict(db.execute(select(Drug.source, func.count(Drug.id)).group_by(Drug.source)).all()),
        "interaction_rules": count(DrugInteraction, DrugInteraction.active.is_(True)),
        "icd_codes": count(IcdCode, IcdCode.active.is_(True)),
        "icd_by_source": dict(db.execute(select(IcdCode.source, func.count(IcdCode.code)).group_by(IcdCode.source)).all()),
        "note": "Starter set only. Import a full list (CSV) to extend it.",
    }


@admin.post("/seed")
def seed_reference(_csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)):
    return drugdb.seed_reference_data(db)


@admin.post("/import-drugs")
async def import_drugs(
    file: UploadFile = File(...), _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)
):
    return drugdb.import_drugs_csv(db, await _read_csv(file))


@admin.post("/import-icd")
async def import_icd(
    file: UploadFile = File(...), _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)
):
    return drugdb.import_icd_csv(db, await _read_csv(file))


class DrugIn(BaseModel):
    generic_name: str = Field(min_length=2, max_length=160)
    classes: list[str] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    atc_code: str | None = Field(default=None, max_length=10)
    max_daily_mg: int | None = Field(default=None, ge=1, le=100000)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("classes")
    @classmethod
    def _lower(cls, v):
        return [c.strip().lower() for c in v if c.strip()]


@admin.post("/drugs", status_code=201)
def upsert_drug(payload: DrugIn, _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)):
    drugdb._upsert_drug(
        db, generic=payload.generic_name, classes=payload.classes, brands=payload.brands, forms=[],
        atc=payload.atc_code, max_mg=payload.max_daily_mg, source="admin", notes=payload.notes, overwrite=True,
    )
    db.commit()
    drugdb.clear_cache()
    return {"generic_name": payload.generic_name}


class InteractionIn(BaseModel):
    a: str = Field(min_length=2, max_length=160)
    b: str = Field(min_length=2, max_length=160)
    severity: str = Field(pattern="^(contraindicated|major|moderate)$")
    message: str = Field(min_length=5, max_length=1000)


@admin.post("/interactions", status_code=201)
def add_interaction(payload: InteractionIn, _csrf: None = Depends(verify_csrf_header), db: Session = Depends(get_db)):
    ak, bk = drugdb.norm_key(payload.a) or payload.a.lower(), drugdb.norm_key(payload.b) or payload.b.lower()
    row = db.scalar(select(DrugInteraction).where(DrugInteraction.a_key == ak, DrugInteraction.b_key == bk))
    if row is None:
        row = DrugInteraction(a_key=ak, b_key=bk, source="admin")
        db.add(row)
    row.severity, row.message, row.active = payload.severity, payload.message, True
    db.commit()
    drugdb.clear_cache()
    return {"id": row.id}

