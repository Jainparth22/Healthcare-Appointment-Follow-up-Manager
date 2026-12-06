"""CI gate on the deterministic triage rules, using the shared eval cases."""
from __future__ import annotations

from app.services.llm.safety import LEVELS, assess_urgency

from tests.eval.triage_cases import CASES

_RANK = {lvl: i for i, lvl in enumerate(LEVELS)}


def test_no_undertriage_ever():
    """Under-triage is the dangerous failure: every case must be >= min_level."""
    failures = [(t, lo, assess_urgency(t)[0]) for t, lo, _hi in CASES if _RANK[assess_urgency(t)[0]] < _RANK[lo]]
    assert not failures, f"under-triaged: {failures}"


def test_overall_accuracy_at_least_90_percent():
    ok = sum(1 for t, lo, hi in CASES if _RANK[lo] <= _RANK[assess_urgency(t)[0]] <= _RANK[hi])
    assert ok / len(CASES) >= 0.90, f"{ok}/{len(CASES)} within the acceptable band"
