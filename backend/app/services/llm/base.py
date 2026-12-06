"""Provider protocol, timeout wrapper, circuit breaker and deterministic fallbacks."""
from __future__ import annotations

import concurrent.futures
import re
import threading
import time
from typing import Iterable, Protocol

from ...schemas import PostVisitDraft, PostVisitSummary, PreVisitSummary
from .safety import assess_urgency


class LLMProvider(Protocol):
    name: str
    model: str

    def available(self) -> bool:
        ...

    def previsit(self, prompt: str, system: str) -> PreVisitSummary:
        """Structured pre-visit summary. May raise."""
        ...

    def postvisit(self, prompt: str, system: str) -> PostVisitDraft:
        """Structured post-visit draft (no medication list). May raise."""
        ...

    def complete_text(self, prompt: str, system: str) -> str:
        """Plain-text completion (Q&A, note drafting). May raise."""
        ...


# --------------------------------------------------------------------------
# Timeout — a hung provider call must never block the request thread.
# --------------------------------------------------------------------------
def call_with_timeout(fn, timeout: float):
    """Run a blocking provider call with a hard timeout (raises TimeoutError).

    The pool is *not* used as a context manager: ``with`` would join the worker
    on exit and silently turn the timeout into "wait for the slow call anyway".
    """
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="llm")
    future = pool.submit(fn)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        raise TimeoutError(f"LLM call exceeded {timeout}s") from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# --------------------------------------------------------------------------
# Circuit breaker — stop hammering (and waiting on) a provider that is down.
# --------------------------------------------------------------------------
class CircuitBreaker:
    def __init__(self, threshold: int = 3, cooldown: float = 60.0) -> None:
        self.threshold = threshold
        self.cooldown = cooldown
        self._failures = 0
        self._open_until = 0.0
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            return time.monotonic() >= self._open_until

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._open_until = time.monotonic() + self.cooldown

    def reset(self) -> None:
        self.record_success()


breaker = CircuitBreaker()


# --------------------------------------------------------------------------
# Deterministic pre-visit fallback
# --------------------------------------------------------------------------
def _chief_complaint(symptoms: str) -> str:
    first = re.split(r"[.\n]", symptoms.strip(), maxsplit=1)[0].strip()
    if not first:
        return "General consultation"
    return (first[:117] + "...") if len(first) > 120 else first


def fallback_previsit(symptoms: str) -> PreVisitSummary:
    urgency, flags = assess_urgency(symptoms)
    return PreVisitSummary(
        urgency_level=urgency,
        chief_complaint=_chief_complaint(symptoms),
        suggested_questions=[
            "What is the most likely cause of my symptoms?",
            "What tests or next steps do you recommend?",
            "Are there warning signs that mean I should seek urgent care?",
        ],
        red_flags=flags,
        urgency_reason="Estimated by keyword rules (AI unavailable)." if urgency != "Low" else None,
    )


# --------------------------------------------------------------------------
# Post-visit: the medication schedule comes from the structured prescription,
# never from model output.
# --------------------------------------------------------------------------
def _fmt_time(t) -> str:
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def render_medication_schedule(prescriptions: Iterable) -> list[str]:
    """Human-readable lines from prescription-like objects (``medication_name``,
    ``dosage``, ``frequency``, ``duration_days``, ``instructions``)."""
    from ..reminders import parse_frequency  # local import: avoid cycle at import time

    lines: list[str] = []
    for p in prescriptions:
        times, _ok = parse_frequency(getattr(p, "frequency", None))
        head = p.medication_name + (f" {p.dosage}" if getattr(p, "dosage", None) else "")
        if getattr(p, "frequency", None):
            when = p.frequency
        else:
            when = "once daily"
        if times:
            when += " (" + ", ".join(_fmt_time(t) for t in times) + ")"
        days = getattr(p, "duration_days", None)
        line = f"{head} — {when}" + (f" for {days} day{'s' if days != 1 else ''}" if days else "")
        if getattr(p, "instructions", None):
            line += f". {p.instructions.strip()}"
        lines.append(line)
    return lines


_FOLLOW = ("follow", "review", "return", "revisit", "come back", "recheck", "re-check", "next visit", "after ")


def fallback_postvisit_draft(notes: str) -> PostVisitDraft:
    """No-AI draft. We cannot rewrite the notes, so we say so plainly instead of
    pretending the raw clinical text is a 'plain-language summary'."""
    trimmed = (notes or "").strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", trimmed) if s.strip()]
    steps = [s for s in sentences if any(k in s.lower() for k in _FOLLOW)][:5]
    text = (
        "Your doctor has recorded the notes below from your visit. "
        "Your medicines and when to take them are listed in the schedule.\n\n"
        f"Doctor's notes: {trimmed}"
    )
    return PostVisitDraft(
        summary_text=text,
        follow_up_steps=steps or ["Contact the clinic if your symptoms persist or get worse."],
        warning_signs=[
            "Severe or sudden worsening of symptoms, chest pain, difficulty breathing, "
            "heavy bleeding or fainting: seek urgent care."
        ],
    )


def assemble_postvisit(
    draft: PostVisitDraft, prescriptions: Iterable, issues: list[str] | None = None
) -> PostVisitSummary:
    return PostVisitSummary(
        summary_text=draft.summary_text,
        medication_schedule=render_medication_schedule(prescriptions),
        follow_up_steps=draft.follow_up_steps,
        warning_signs=draft.warning_signs,
        validation_issues=issues or [],
    )
