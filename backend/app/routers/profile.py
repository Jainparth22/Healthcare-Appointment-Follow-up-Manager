"""Patient health profile, account preferences and dependents (family members)."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db, utcnow
from ..errors import Forbidden, NotFound
from ..models import ROLE_PATIENT, Dependent, PatientProfile, User
from ..schemas import DeleteAccountIn, DependentIn, ProfileIn
from ..security import require_role, verify_csrf_header

router = APIRouter(prefix="/api/profile", tags=["profile"])

_PROFILE_FIELDS = (
    "date_of_birth", "sex", "blood_group", "allergies", "conditions",
    "current_medications", "emergency_contact_name", "emergency_contact_phone",
)


def _profile(db: Session, user: User) -> PatientProfile:
    prof = db.scalar(select(PatientProfile).where(PatientProfile.user_id == user.id))
    if prof is None:
        prof = PatientProfile(user_id=user.id, no_show_count=0)
        db.add(prof)
        db.commit()
        db.refresh(prof)
    return prof


def _profile_body(user: User, prof: PatientProfile) -> dict:
    body = {f: (getattr(prof, f).isoformat() if f == "date_of_birth" and prof.date_of_birth else getattr(prof, f))
            for f in _PROFILE_FIELDS}
    import json as _json

    body.update(
        full_name=user.full_name, email=user.email, phone=user.phone,
        language=user.language, notify_channel=user.notify_channel,
        no_show_count=prof.no_show_count,
        ai_consent=prof.ai_consent, share_history=prof.share_history,
        dose_prefs=_json.loads(prof.dose_prefs_json) if prof.dose_prefs_json else {},
        ai_consent_required=settings.REQUIRE_AI_CONSENT,
    )
    return body


@router.get("")
def get_profile(user: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    return _profile_body(user, _profile(db, user))


@router.put("")
def update_profile(
    payload: ProfileIn,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    prof = _profile(db, user)
    data = payload.model_dump(exclude_unset=True)
    for f in _PROFILE_FIELDS:
        if f in data:
            setattr(prof, f, data[f])
    if "ai_consent" in data and data["ai_consent"] is not None:
        if data["ai_consent"] and not prof.ai_consent:
            prof.ai_consent_at = utcnow()
        prof.ai_consent = data["ai_consent"]
    if "share_history" in data and data["share_history"] is not None:
        prof.share_history = data["share_history"]
    if "dose_prefs" in data and data["dose_prefs"] is not None:
        import json as _json

        prof.dose_prefs_json = _json.dumps(data["dose_prefs"]) if data["dose_prefs"] else None
    for f in ("phone", "language", "notify_channel"):
        if f in data and data[f] is not None:
            setattr(user, f, data[f])
    if user.notify_channel in ("sms", "whatsapp") and not user.phone:
        from ..errors import UnprocessableEntity

        db.rollback()
        raise UnprocessableEntity("Add a phone number before choosing SMS or WhatsApp notifications")
    db.commit()
    db.refresh(prof)
    return _profile_body(user, prof)


def _dep_body(d: Dependent) -> dict:
    return {
        "id": d.id, "full_name": d.full_name, "relation": d.relation,
        "date_of_birth": d.date_of_birth.isoformat() if d.date_of_birth else None,
        "sex": d.sex, "allergies": d.allergies, "conditions": d.conditions,
    }


@router.get("/dependents")
def list_dependents(user: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    rows = db.scalars(select(Dependent).where(Dependent.owner_id == user.id).order_by(Dependent.id)).all()
    return [_dep_body(d) for d in rows]


@router.post("/dependents", status_code=201)
def add_dependent(
    payload: DependentIn,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    count = len(db.scalars(select(Dependent.id).where(Dependent.owner_id == user.id)).all())
    if count >= 10:
        from ..errors import Conflict

        raise Conflict("You can add up to 10 family members")
    d = Dependent(owner_id=user.id, **payload.model_dump())
    db.add(d)
    db.commit()
    db.refresh(d)
    return _dep_body(d)


@router.delete("/dependents/{dependent_id}", status_code=204)
def delete_dependent(
    dependent_id: int,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    d = db.get(Dependent, dependent_id)
    if d is None:
        raise NotFound("Family member not found")
    if d.owner_id != user.id:
        raise Forbidden("Not your family member")
    db.delete(d)
    db.commit()


@router.get("/export")
def export_my_data(
    user: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)
):
    """Everything the clinic holds about you, as JSON (data portability)."""
    from fastapi.responses import JSONResponse

    from ..services import data_rights

    return JSONResponse(
        data_rights.export_patient(db, user),
        headers={"Content-Disposition": 'attachment; filename="my-health-data.json"'},
    )


@router.post("/delete-account")
def delete_my_account(
    payload: DeleteAccountIn,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    """Anonymise the account and erase personal data the clinic need not keep.

    Clinical records are retained (de-identified) for the statutory period."""
    from ..errors import BadRequest
    from ..security import verify_password
    from ..services import data_rights

    if not verify_password(payload.password, user.password_hash):
        raise BadRequest("Password is incorrect")
    return data_rights.delete_account(db, user)
