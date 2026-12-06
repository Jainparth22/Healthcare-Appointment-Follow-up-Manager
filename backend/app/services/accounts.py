"""Account creation & authentication (shared by API and HTML flows)."""
from __future__ import annotations

import datetime as dt

import jwt
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import utcnow
from ..errors import Conflict, Unauthorized, UnprocessableEntity
from ..models import ROLE_PATIENT, User
from ..security import hash_password, verify_password
from ..validators import normalise_email, validate_email_address


def register_user(
    db: Session,
    *,
    email: str,
    password: str,
    full_name: str,
    phone: str | None = None,
    role: str = ROLE_PATIENT,
) -> User:
    # Validated HERE, not just in the Pydantic schemas: the HTML /register form
    # posts plain `Form(...)` strings and the seed script calls this directly,
    # so schema-only validation let invalid addresses into the database.
    try:
        email = validate_email_address(email)
    except ValueError as exc:
        raise UnprocessableEntity(str(exc)) from exc
    if not full_name or not full_name.strip():
        raise UnprocessableEntity("Full name is required")
    existing = db.scalar(select(User).where(User.email == email))
    if existing is not None:
        raise Conflict("An account with this email already exists")
    user = User(
        email=email,
        password_hash=hash_password(password),
        full_name=full_name.strip(),
        phone=phone,
        role=role,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:  # race on unique email
        db.rollback()
        raise Conflict("An account with this email already exists")
    db.refresh(user)
    return user


MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15
RESET_TOKEN_MINUTES = 30


def authenticate(db: Session, email: str, password: str) -> User:
    """Check credentials with per-account lockout (independent of the per-IP rate
    limit, which an attacker can sidestep by rotating addresses)."""
    # Same normalisation as registration, so `Test@Example.com` finds the row
    # stored as `test@example.com`. A malformed address is normalised loosely
    # and simply misses, giving the same 401 as a wrong password.
    user = db.scalar(select(User).where(User.email == normalise_email(email)))
    if user is None:
        verify_password(password, "$2b$12$" + "x" * 53)  # equalise timing for unknown emails
        raise Unauthorized("Invalid email or password")
    now = utcnow()
    if user.locked_until is not None and user.locked_until > now:
        raise Unauthorized("Too many failed attempts. Try again later or reset your password.")
    if not user.is_active:
        raise Unauthorized("Invalid email or password")
    if not verify_password(password, user.password_hash):
        user.failed_logins = (user.failed_logins or 0) + 1
        if user.failed_logins >= MAX_FAILED_LOGINS:
            user.locked_until = now + dt.timedelta(minutes=LOCKOUT_MINUTES)
            user.failed_logins = 0
        db.commit()
        raise Unauthorized("Invalid email or password")
    if user.failed_logins or user.locked_until:
        user.failed_logins = 0
        user.locked_until = None
        db.commit()
    return user


def _pw_fingerprint(user: User) -> str:
    return user.password_hash[-12:]


def create_reset_token(user: User) -> str:
    """Signed, short-lived and SINGLE-USE: it embeds a fingerprint of the current
    password hash, so it stops working the moment the password changes."""
    payload = {
        "sub": str(user.id), "purpose": "reset", "pf": _pw_fingerprint(user),
        "exp": utcnow() + dt.timedelta(minutes=RESET_TOKEN_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def reset_password(db: Session, token: str, new_password: str) -> User:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise Unauthorized("This reset link is invalid or has expired") from exc
    if payload.get("purpose") != "reset":
        raise Unauthorized("This reset link is invalid or has expired")
    user = db.get(User, int(payload["sub"]))
    if user is None or payload.get("pf") != _pw_fingerprint(user):
        raise Unauthorized("This reset link is invalid or has expired")
    set_password(db, user, new_password)
    return user


def set_password(db: Session, user: User, new_password: str) -> None:
    if len(new_password) < 8:
        raise UnprocessableEntity("Password must be at least 8 characters")
    user.password_hash = hash_password(new_password)
    user.token_version = (user.token_version or 0) + 1  # sign out every device
    user.failed_logins = 0
    user.locked_until = None
    db.commit()
