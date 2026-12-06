"""Google Calendar OAuth (JSON + redirects).

``authorize`` builds a consent URL with a signed, short-lived ``state`` value
and keeps a nonce and PKCE verifier in an httpOnly cookie. ``callback`` accepts
the code only from the browser holding that cookie, then stores encrypted
credentials.
All endpoints degrade to a clear message when Google isn't configured.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets

import jwt
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

import logging

from ..config import settings
from ..database import get_db
from ..models import ROLE_ADMIN, ROLE_DOCTOR, User
from ..security import get_current_user
from ..services import calendar as gcal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/integrations/google", tags=["integrations"])


STATE_COOKIE = "hcv_oauth"
STATE_COOKIE_PATH = "/api/integrations/google"


def _state_key() -> str:
    # A separate key, so a state value can never be accepted as anything else.
    return hmac.new(settings.SECRET_KEY.encode(), b"google-oauth-state", hashlib.sha256).hexdigest()


def _digest(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def _state_token(user_id: int, nonce: str) -> str:
    """The value sent to Google. It holds no secret: only a hash of the browser's nonce."""
    exp = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    return jwt.encode({"sub": str(user_id), "n": _digest(nonce), "exp": exp},
                      _state_key(), algorithm=settings.JWT_ALGORITHM)


def _state_user(state: str | None, nonce: str) -> int | None:
    """The user who started the flow, only if this browser holds the matching nonce."""
    if not state or not nonce:
        return None
    try:
        payload = jwt.decode(state, _state_key(), algorithms=[settings.JWT_ALGORITHM])
        if not hmac.compare_digest(str(payload["n"]), _digest(nonce)):
            return None
        return int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


def _home_for(role: str) -> str:
    if role == ROLE_ADMIN:
        return "/admin"
    if role == ROLE_DOCTOR:
        return "/doctor"
    return "/patient"


@router.get("/status")
def google_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return gcal.get_status(db, user.id)


@router.get("/authorize")
def google_authorize(user: User = Depends(get_current_user)):
    if not gcal.is_configured():
        return {"configured": False, "detail": "Google Calendar is not configured on this server"}
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    url = gcal.authorize_url(_state_token(user.id, nonce), verifier)
    response = RedirectResponse(url, status_code=307)
    # The nonce and PKCE verifier stay in this browser; they never go to Google.
    response.set_cookie(STATE_COOKIE, f"{nonce}.{verifier}", max_age=600, httponly=True,
                        secure=settings.COOKIE_SECURE, samesite="lax", path=STATE_COOKIE_PATH)
    return response


@router.get("/callback")
def google_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    nonce, _, verifier = request.cookies.get(STATE_COOKIE, "").partition(".")
    user_id = _state_user(state, nonce)
    if error:
        logger.warning("google callback error param %s (request_id logged)", error)
        return RedirectResponse("/?google=error", status_code=303)
    if not code or user_id is None:
        logger.warning("google callback missing code or invalid state (user_id=%s)", user_id)
        return RedirectResponse("/?google=error", status_code=303)
    user = db.get(User, user_id)
    if user is None:
        logger.warning("google callback user not found %s", user_id)
        return RedirectResponse("/?google=error", status_code=303)
    try:
        gcal.handle_callback(db, user_id, code, state, verifier)
    except Exception as exc:  # noqa: BLE001 - surface as a soft error, never a 500 page
        logger.warning("google handle_callback failed for user %s: %s", user_id, exc)
        return RedirectResponse(f"{_home_for(user.role)}?google=error", status_code=303)
    response = RedirectResponse(f"{_home_for(user.role)}?google=connected", status_code=303)
    response.delete_cookie(STATE_COOKIE, path=STATE_COOKIE_PATH)
    return response


@router.post("/disconnect")
def google_disconnect(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    gcal.disconnect(db, user.id)
    return {"detail": "disconnected"}
