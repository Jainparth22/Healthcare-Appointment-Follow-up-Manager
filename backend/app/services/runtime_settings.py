"""Admin-editable operational settings.

Design rules:
* **Whitelist only.** Every editable key is declared in ``REGISTRY`` with a type,
  bounds and help text. Anything not listed (``SECRET_KEY``, API keys, database
  URL, cookie flags, ``ENV``...) can never be changed from the web: a settings
  page must not be a path to credential theft or to switching off security.
* **Overrides live in the database** (``app_settings``) on top of environment
  defaults, and are applied by mutating the shared ``settings`` object, so the
  rest of the code keeps reading ``settings.X`` unchanged.
* **Multi-process safe.** Every process re-syncs from the database at most every
  ``REFRESH_SECONDS`` (web: on request; Celery: before each task), so a change on
  one worker reaches the others without a restart.
* **Auditable and reversible.** Each change is written to the audit log with the
  old and new value; "reset" removes the override and restores the env default.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import AppSetting
from . import events

REFRESH_SECONDS = 20.0


@dataclass(frozen=True)
class Def:
    key: str
    label: str
    group: str
    kind: str  # int | float | bool | str | choice
    help: str = ""
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = ()
    max_len: int = 200


REGISTRY: tuple[Def, ...] = (
    # ---- Clinic identity
    Def("EMAIL_FROM_NAME", "Clinic name", "Clinic", "str", "Shown in emails, invoices and prescriptions.", max_len=80),
    Def("CLINIC_ADDRESS", "Clinic address", "Clinic", "str", "Printed on invoices.", max_len=300),
    Def("CLINIC_GSTIN", "GSTIN", "Clinic", "str", "Leave empty if not registered.", max_len=20),
    Def("GST_RATE_PERCENT", "GST rate on consultations (%)", "Clinic", "float",
        "Healthcare services are normally exempt: keep 0 unless your accountant says otherwise.", 0, 28),
    # ---- Booking rules
    Def("HOLD_MINUTES", "Slot hold time (minutes)", "Booking", "int", "How long a slot stays reserved while a patient fills the form.", 2, 60),
    Def("SLOT_WINDOW_DAYS", "Booking window (days ahead)", "Booking", "int", "How far ahead patients can book.", 7, 180),
    Def("MAX_ACTIVE_APPOINTMENTS", "Max active appointments per patient", "Booking", "int", "Stops slot hoarding.", 1, 20),
    Def("CANCEL_CUTOFF_HOURS", "Late-cancellation cut-off (hours)", "Booking", "int", "Cancelling closer than this is flagged late (and not refunded).", 0, 72),
    Def("NO_SHOW_GRACE_MINUTES", "No-show grace (minutes)", "Booking", "int", "Wait this long after the start time before marking a no-show.", 0, 120),
    Def("COMPLETE_EARLY_GRACE_MINUTES", "Complete visit early by (minutes)", "Booking", "int", "How long before the start a doctor may complete a visit.", 0, 240),
    Def("WAITLIST_MAX_ACTIVE", "Max waitlist entries per patient", "Booking", "int", "", 1, 20),
    # ---- AI & privacy
    Def("REQUIRE_SUMMARY_APPROVAL", "Doctor must approve AI summaries", "AI & privacy", "bool",
        "Strongly recommended. When off, AI drafts are released to patients immediately."),
    Def("REQUIRE_AI_CONSENT", "Require patient consent for AI", "AI & privacy", "bool",
        "When on, symptom text is sent to the external AI only for patients who opted in."),
    Def("SUMMARY_NUDGE_HOURS", "Nudge doctor about unapproved drafts after (hours)", "AI & privacy", "int", "", 1, 72),
    Def("LLM_TIMEOUT_SECONDS", "AI request timeout (seconds)", "AI & privacy", "float", "Slower answers fall back to the offline check.", 3, 60),
    # ---- Payments
    Def("PAYMENTS_ENABLED", "Require online payment to confirm", "Payments", "bool",
        "Only doctors with a fee > 0 are charged. Needs a real provider in production."),
    # ---- Notifications
    Def("EMAIL_MAX_ATTEMPTS", "Email retry attempts before dead-letter", "Notifications", "int", "", 1, 20),
)
_BY_KEY = {d.key: d for d in REGISTRY}
_DEFAULTS: dict[str, object] = {d.key: getattr(settings, d.key) for d in REGISTRY}

_lock = threading.Lock()
_last_sync = 0.0
_applied: set[str] = set()  # keys currently overridden in THIS process


class SettingError(ValueError):
    """The submitted value is not acceptable (message is shown to the admin)."""


def coerce(d: Def, raw: object) -> object:
    try:
        if d.kind == "bool":
            if isinstance(raw, bool):
                return raw
            if str(raw).lower() in ("true", "1", "yes", "on"):
                return True
            if str(raw).lower() in ("false", "0", "no", "off"):
                return False
            raise ValueError
        if d.kind == "int":
            if isinstance(raw, bool) or (isinstance(raw, float) and raw != int(raw)):
                raise ValueError
            val: object = int(raw)
        elif d.kind == "float":
            val = float(raw)
        elif d.kind == "choice":
            val = str(raw)
            if val not in d.choices:
                raise SettingError(f"{d.label}: choose one of {', '.join(d.choices)}")
            return val
        else:
            val = str(raw).strip()
            if len(val) > d.max_len:
                raise SettingError(f"{d.label}: at most {d.max_len} characters")
            return val
    except SettingError:
        raise
    except (TypeError, ValueError):
        raise SettingError(f"{d.label}: expected a {'whole number' if d.kind == 'int' else d.kind}") from None
    if d.min is not None and val < d.min or d.max is not None and val > d.max:  # type: ignore[operator]
        raise SettingError(f"{d.label}: must be between {d.min:g} and {d.max:g}")
    return val


def _guard(key: str, value: object) -> None:
    """Cross-field safety rules that must hold no matter who edits."""
    if key == "PAYMENTS_ENABLED" and value is True:
        if settings.ENV.lower() in ("production", "prod") and settings.PAYMENT_PROVIDER == "mock":
            raise SettingError("Online payments cannot be enabled with the mock provider in production")
    if key == "REQUIRE_SUMMARY_APPROVAL" and value is False:
        # allowed, but loud: the audit entry records who removed the human review
        pass


def _apply(key: str, value: object) -> None:
    setattr(settings, key, value)


def snapshot() -> list[dict]:
    """Current value / default / source for every editable setting (for the page)."""
    out = []
    for d in REGISTRY:
        cur = getattr(settings, d.key)
        out.append(
            {
                "key": d.key, "label": d.label, "group": d.group, "kind": d.kind, "help": d.help,
                "min": d.min, "max": d.max, "choices": list(d.choices), "max_len": d.max_len,
                "value": cur, "default": _DEFAULTS[d.key], "overridden": cur != _DEFAULTS[d.key],
            }
        )
    return out


def sync_from_db(db: Session) -> int:
    """Make this process match the database: overrides applied, everything else default."""
    global _last_sync
    rows = {r.key: r for r in db.scalars(select(AppSetting)).all()}
    n = 0
    with _lock:
        # Only touch keys that have (or just lost) an override: a key nobody has
        # edited keeps whatever the environment gave it.
        for d in REGISTRY:
            row = rows.get(d.key)
            if row is None:
                if d.key in _applied:
                    _apply(d.key, _DEFAULTS[d.key])
                    _applied.discard(d.key)
                continue
            try:
                _apply(d.key, coerce(d, json.loads(row.value_json)))
                _applied.add(d.key)
                n += 1
            except (SettingError, ValueError):
                _apply(d.key, _DEFAULTS[d.key])  # a corrupt row must never break the app
                _applied.discard(d.key)
        _last_sync = time.monotonic()
    return n


def maybe_refresh(db: Session | None = None) -> None:
    """Cheap per-request/per-task hook: re-sync at most every ``REFRESH_SECONDS``."""
    if time.monotonic() - _last_sync < REFRESH_SECONDS:
        return
    from ..database import SessionLocal

    own = db is None
    session = db or SessionLocal()
    try:
        sync_from_db(session)
    except Exception:  # noqa: BLE001 - e.g. table not created yet on first boot
        session.rollback()
    finally:
        if own:
            session.close()


def update(db: Session, actor, values: dict[str, object], ip: str | None = None) -> list[dict]:
    """Validate everything first, then persist + apply atomically. Returns the changes."""
    clean: dict[str, object] = {}
    for key, raw in values.items():
        d = _BY_KEY.get(key)
        if d is None:
            raise SettingError(f"{key} is not an editable setting")
        val = coerce(d, raw)
        _guard(key, val)
        clean[key] = val

    changes = []
    for key, val in clean.items():
        old = getattr(settings, key)
        if val == old:
            continue
        row = db.get(AppSetting, key)
        if val == _DEFAULTS[key]:  # back to the default: drop the override
            if row is not None:
                db.delete(row)
        elif row is None:
            db.add(AppSetting(key=key, value_json=json.dumps(val), updated_by_id=actor.id))
        else:
            row.value_json = json.dumps(val)
            row.updated_by_id = actor.id
        events.audit(db, actor=actor, action="update_setting", resource="setting", ip=ip,
                     detail=f"{key}: {old!r} -> {val!r}")
        changes.append({"key": key, "old": old, "new": val})
    db.commit()
    with _lock:
        for c in changes:
            _apply(c["key"], c["new"])
            (_applied.add if c["new"] != _DEFAULTS[c["key"]] else _applied.discard)(c["key"])
    return changes


def reset(db: Session, actor, key: str, ip: str | None = None) -> dict:
    d = _BY_KEY.get(key)
    if d is None:
        raise SettingError(f"{key} is not an editable setting")
    old = getattr(settings, key)
    row = db.get(AppSetting, key)
    if row is not None:
        db.delete(row)
    events.audit(db, actor=actor, action="reset_setting", resource="setting", ip=ip,
                 detail=f"{key}: {old!r} -> default {_DEFAULTS[key]!r}")
    db.commit()
    with _lock:
        _apply(key, _DEFAULTS[key])
        _applied.discard(key)
    return {"key": key, "old": old, "new": _DEFAULTS[key]}


def reset_memory_to_defaults() -> None:
    """For tests: forget every override in this process."""
    global _last_sync
    with _lock:
        for d in REGISTRY:
            _apply(d.key, _DEFAULTS[d.key])
        _applied.clear()
        _last_sync = 0.0
