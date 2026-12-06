"""One-tap links in messages (medication "taken").

Why this exists: a reminder e-mail/SMS is only useful if acting on it takes one
tap. The link carries a signed, expiring token instead of requiring a login.

Safety: mail scanners and link-preview bots *GET* every URL, so a GET must never
change state. The GET renders a confirmation page; only the button's POST records
the dose as taken.
"""
from __future__ import annotations

import datetime as dt

import jwt

from ..config import settings
from ..database import utcnow

ACK_TTL_HOURS = 72


def make_ack_token(reminder_id: int) -> str:
    return jwt.encode(
        {"purpose": "ack", "rid": reminder_id, "exp": utcnow() + dt.timedelta(hours=ACK_TTL_HOURS)},
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def read_ack_token(token: str) -> int | None:
    try:
        data = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    if data.get("purpose") != "ack":
        return None
    return int(data["rid"])


def ack_url(reminder_id: int) -> str:
    return f"{settings.BASE_URL}/r/{make_ack_token(reminder_id)}"
