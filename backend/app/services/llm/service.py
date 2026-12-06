"""Orchestration: sanitise → prompt → provider (timeout + breaker) → validate /
reconcile → persist the ``Summary`` row. Booking/visit flows call these and never
see an exception from the LLM layer.

Guarantees:
* pre-visit urgency is ``max(LLM, deterministic red-flag rules)`` — the model
  can raise urgency but can never lower what the rules found;
* the post-visit medication schedule is rendered from the doctor's structured
  prescriptions, never from model text;
* a post-visit draft that invents doses/medicines is rejected → deterministic
  fallback, with the problems recorded for the doctor;
* post-visit drafts start ``pending`` and reach the patient only after approval.
"""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...config import settings
from ...models import (
    APPROVAL_APPROVED,
    APPROVAL_PENDING,
    SUMMARY_FALLBACK,
    SUMMARY_OK,
    SUMMARY_POSTVISIT,
    SUMMARY_PREVISIT,
    Appointment,
    Summary,
)
from ...schemas import PostVisitDraft, PostVisitSummary, PreVisitSummary
from . import base
from .base import (
    assemble_postvisit,
    call_with_timeout,
    fallback_postvisit_draft,
    fallback_previsit,
    render_medication_schedule,
)
from .factory import get_provider
from .prompts import POSTVISIT_SYSTEM, PREVISIT_SYSTEM, postvisit_prompt, previsit_prompt
from .safety import (
    assess_urgency,
    reconcile_urgency,
    sanitize_for_llm,
    validate_postvisit_text,
)

logger = logging.getLogger(__name__)


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _configure_breaker() -> None:
    base.breaker.threshold = settings.LLM_BREAKER_THRESHOLD
    base.breaker.cooldown = settings.LLM_BREAKER_COOLDOWN_SECONDS


def _call(provider, fn):
    """Run ``fn`` under timeout + circuit breaker. Raises on any failure."""
    _configure_breaker()
    if not provider.available():
        raise RuntimeError("LLM provider not configured")
    if not base.breaker.allow():
        raise RuntimeError("LLM circuit open (recent repeated failures)")
    try:
        result = call_with_timeout(fn, settings.LLM_TIMEOUT_SECONDS)
    except Exception:
        base.breaker.record_failure()
        raise
    base.breaker.record_success()
    return result


# --------------------------------------------------------------------------
# Pre-visit
# --------------------------------------------------------------------------
def latest_summary(db: Session, appointment_id: int, kind: str) -> Summary | None:
    return db.scalars(
        select(Summary)
        .where(Summary.appointment_id == appointment_id, Summary.kind == kind)
        .order_by(Summary.id.desc())
    ).first()


def generate_previsit_summary(
    db: Session, appointment: Appointment, profile: str = "", allow_llm: bool = True
) -> Summary:
    """Structured pre-visit summary from the appointment's symptoms."""
    symptoms = appointment.symptoms or ""
    clean = sanitize_for_llm(symptoms)
    input_hash = _hash(clean, profile, str(allow_llm))

    existing = latest_summary(db, appointment.id, SUMMARY_PREVISIT)
    if existing is not None and existing.input_hash == input_hash:
        return existing  # unchanged input: no new call, no duplicate row

    prompt = previsit_prompt(symptoms, profile)
    provider = get_provider()
    status = SUMMARY_OK
    raw = None
    started = time.monotonic()
    try:
        if not allow_llm:
            raise RuntimeError("patient has not consented to AI processing")
        data: PreVisitSummary = _call(provider, lambda: provider.previsit(prompt, PREVISIT_SYSTEM))
        raw = data.model_dump_json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("pre-visit LLM failed (%s); using fallback", exc)
        data = fallback_previsit(clean)
        status = SUMMARY_FALLBACK
        raw = f"[fallback] {exc}"
    latency = int((time.monotonic() - started) * 1000)

    # Safety net: the rules can only RAISE urgency, never lower it.
    rule_level, flags = assess_urgency(clean)
    final_level, escalated = reconcile_urgency(data.urgency_level, rule_level)
    if escalated:
        logger.warning(
            "urgency escalated %s -> %s by rules (appointment %s, flags=%s)",
            data.urgency_level, final_level, appointment.id, flags,
        )
    data = data.model_copy(
        update={
            "urgency_level": final_level,
            "red_flags": list(dict.fromkeys([*data.red_flags, *flags])),
            "escalated": escalated or data.escalated,
            "urgency_reason": data.urgency_reason
            or ("Red-flag symptoms detected: " + ", ".join(flags) if flags else None),
        }
    )

    summary = Summary(
        appointment_id=appointment.id,
        kind=SUMMARY_PREVISIT,
        provider=provider.name,
        model=provider.model,
        prompt=prompt,
        raw_output=raw,
        data_json=data.model_dump_json(),
        status=status,
        latency_ms=latency,
        approval_status=APPROVAL_APPROVED,
        input_hash=input_hash,
    )
    db.add(summary)
    db.commit()
    db.refresh(summary)
    return summary


# --------------------------------------------------------------------------
# Post-visit
# --------------------------------------------------------------------------
def prescriptions_text(prescriptions: Iterable) -> str:
    return "\n".join(render_medication_schedule(prescriptions))


def generate_postvisit_summary(
    db: Session,
    appointment: Appointment,
    notes: str,
    prescriptions: Iterable = (),
    *,
    commit: bool = True,
    allow_llm: bool = True,
    extra_context: str = "",
) -> Summary:
    """Patient-friendly post-visit draft from the doctor's notes + prescriptions.

    With ``commit=False`` the row is only flushed so the caller can make visit
    completion one atomic transaction.
    """
    prescriptions = list(prescriptions)
    rx_text = prescriptions_text(prescriptions)
    llm_notes = notes + (f"\nDiagnoses recorded by the doctor: {extra_context}" if extra_context else "")
    prompt = postvisit_prompt(llm_notes, rx_text)
    provider = get_provider()
    status = SUMMARY_OK
    raw: str | None = None
    issues: list[str] = []
    started = time.monotonic()
    try:
        if not allow_llm:
            raise RuntimeError("patient has not consented to AI processing")
        draft: PostVisitDraft = _call(provider, lambda: provider.postvisit(prompt, POSTVISIT_SYSTEM))
        raw = draft.model_dump_json()
        issues = validate_postvisit_text(
            draft.summary_text,
            notes=llm_notes,
            prescription_text=rx_text,
            drug_names=[p.medication_name for p in prescriptions],
        )
        if issues:
            logger.warning("post-visit LLM draft rejected: %s", issues)
            draft = fallback_postvisit_draft(notes)
            status = SUMMARY_FALLBACK
    except Exception as exc:  # noqa: BLE001
        logger.warning("post-visit LLM failed (%s); using fallback", exc)
        draft = fallback_postvisit_draft(notes)
        status = SUMMARY_FALLBACK
        raw = f"[fallback] {exc}"
    latency = int((time.monotonic() - started) * 1000)

    parsed = assemble_postvisit(draft, prescriptions, issues)
    summary = Summary(
        appointment_id=appointment.id,
        kind=SUMMARY_POSTVISIT,
        provider=provider.name,
        model=provider.model,
        prompt=prompt,
        raw_output=raw,
        data_json=parsed.model_dump_json(),
        status=status,
        latency_ms=latency,
        approval_status=APPROVAL_PENDING if settings.REQUIRE_SUMMARY_APPROVAL else APPROVAL_APPROVED,
        input_hash=_hash(sanitize_for_llm(notes), rx_text),
    )
    db.add(summary)
    if commit:
        db.commit()
        db.refresh(summary)
    else:
        db.flush()
    return summary


def parse_postvisit_row(summary: Summary) -> PostVisitSummary:
    return PostVisitSummary.model_validate_json(summary.data_json)
