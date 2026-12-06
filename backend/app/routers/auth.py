"""Auth API (JSON). The HTML login/register forms live in routers/pages.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..errors import BadRequest
from ..infra import ratelimit
from ..models import ROLE_PATIENT, User
from pydantic import BaseModel, Field

from ..config import settings
from ..schemas import LoginIn, RegisterIn, TokenOut, UserOut
from ..security import (
    clear_auth_cookies,
    create_access_token,
    get_current_user,
    set_auth_cookies,
)
from ..services.accounts import (
    authenticate,
    create_reset_token,
    register_user,
    reset_password,
    set_password,
)
from ..services.email import enqueue_email
from ..security import verify_csrf_header
from ..security import verify_password as _verify_password
from sqlalchemy import select
from ..validators import normalise_email

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/register", response_model=TokenOut, status_code=201)
def register(payload: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)):
    if not ratelimit.allow("register", _client_ip(request), limit=10, window_seconds=3600):
        raise BadRequest("Too many registration attempts; try again later")
    # Self-registration is always a patient account (staff are created by admin).
    user = register_user(
        db,
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
        phone=payload.phone,
        role=ROLE_PATIENT,
    )
    set_auth_cookies(response, user)
    return TokenOut(access_token=create_access_token(user), role=user.role)


@router.post("/login", response_model=TokenOut)
def login(payload: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    if not ratelimit.allow("login", _client_ip(request), limit=10, window_seconds=300):
        raise BadRequest("Too many login attempts; try again later")
    user = authenticate(db, payload.email, payload.password)
    set_auth_cookies(response, user)
    return TokenOut(access_token=create_access_token(user), role=user.role)


@router.post("/logout")
def logout(response: Response):
    clear_auth_cookies(response)
    return {"detail": "logged out"}


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


class ForgotIn(BaseModel):
    email: str


class ResetIn(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


@router.post("/forgot")
def forgot_password(payload: ForgotIn, request: Request, db: Session = Depends(get_db)):
    """Always answers 200 so the endpoint cannot be used to discover accounts."""
    if not ratelimit.allow("forgot", _client_ip(request), limit=5, window_seconds=3600):
        raise BadRequest("Too many requests; try again later")
    user = db.scalar(select(User).where(User.email == normalise_email(payload.email)))
    if user is not None and user.is_active:
        token = create_reset_token(user)
        enqueue_email(
            to_email=user.email,
            subject="Reset your password",
            text=(
                f"Hi {user.full_name},\n\nUse this link within 30 minutes to choose a new password:\n"
                f"{settings.BASE_URL}/reset-password?token={token}\n\n"
                "If you did not ask for this, ignore this email - your password is unchanged."
            ),
            kind="password_reset",
            dedupe_key=f"reset:{user.id}:{token[-16:]}",
        )
    return {"detail": "If that email is registered, a reset link has been sent."}


@router.post("/reset")
def reset(payload: ResetIn, db: Session = Depends(get_db)):
    reset_password(db, payload.token, payload.new_password)
    return {"detail": "Password updated. Please sign in again."}


@router.post("/change-password")
def change_password(
    payload: ChangePasswordIn,
    response: Response,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not _verify_password(payload.current_password, user.password_hash):
        raise BadRequest("Current password is incorrect")
    set_password(db, user, payload.new_password)
    set_auth_cookies(response, user)  # this device stays signed in with a fresh token
    return TokenOut(access_token=create_access_token(user), role=user.role)


@router.post("/logout-all")
def logout_all(
    response: Response,
    _csrf: None = Depends(verify_csrf_header),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke every token issued to this account (all devices)."""
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    clear_auth_cookies(response)
    return {"detail": "signed out everywhere"}
