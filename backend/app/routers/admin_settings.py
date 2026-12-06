"""Admin settings API (the page at /admin/settings drives this)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..errors import UnprocessableEntity
from ..models import ROLE_ADMIN, User
from ..security import get_current_user, require_role, verify_csrf_header
from ..services import runtime_settings as rs

router = APIRouter(prefix="/api/admin/settings", tags=["admin-settings"],
                   dependencies=[Depends(require_role(ROLE_ADMIN))])


class SettingsIn(BaseModel):
    values: dict[str, object]


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.get("")
def list_settings():
    groups: dict[str, list[dict]] = {}
    for item in rs.snapshot():
        groups.setdefault(item["group"], []).append(item)
    return {"groups": groups}


@router.put("")
def save_settings(
    payload: SettingsIn,
    request: Request,
    _csrf: None = Depends(verify_csrf_header),
    admin: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """All-or-nothing: if any value is invalid nothing is changed."""
    try:
        changes = rs.update(db, admin, payload.values, _ip(request))
    except rs.SettingError as exc:
        raise UnprocessableEntity(str(exc)) from exc
    return {"changed": changes}


@router.delete("/{key}")
def reset_setting(
    key: str,
    request: Request,
    _csrf: None = Depends(verify_csrf_header),
    admin: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return rs.reset(db, admin, key, _ip(request))
    except rs.SettingError as exc:
        raise UnprocessableEntity(str(exc)) from exc
