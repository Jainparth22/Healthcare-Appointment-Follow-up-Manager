"""Score the configured LLM provider (with the safety layer on top) on the shared
triage cases, and compare it to the rules alone.

    cd backend && python -m tools.eval_llm

Needs GEMINI_API_KEY / ANTHROPIC_API_KEY. Prints per-case results, under-triage
count (the number that matters), accuracy and how often the rules had to escalate
the model.
"""
from __future__ import annotations

import sys

from app.services.llm.factory import get_provider
from app.services.llm.prompts import PREVISIT_SYSTEM, previsit_prompt
from app.services.llm.safety import LEVELS, assess_urgency, reconcile_urgency
from tests.eval.triage_cases import CASES

RANK = {lvl: i for i, lvl in enumerate(LEVELS)}


def main() -> int:
    provider = get_provider()
    if not provider.available():
        print(f"provider {provider.name!r} has no API key configured")
        return 2
    raw_under = final_under = escalations = ok_final = 0
    for text, lo, hi in CASES:
        try:
            llm_level = provider.previsit(previsit_prompt(text), PREVISIT_SYSTEM).urgency_level
        except Exception as exc:  # noqa: BLE001
            print(f"ERR  {text[:50]!r}: {exc}")
            llm_level = "Low"
        rule_level, _ = assess_urgency(text)
        final, esc = reconcile_urgency(llm_level, rule_level)
        raw_under += RANK[llm_level] < RANK[lo]
        final_under += RANK[final] < RANK[lo]
        escalations += esc
        ok = RANK[lo] <= RANK[final] <= RANK[hi]
        ok_final += ok
        print(f"{'ok ' if ok else 'BAD'} llm={llm_level:<6} rules={rule_level:<6} final={final:<6} {text[:60]}")
    n = len(CASES)
    print(f"\nprovider={provider.name}/{provider.model}  cases={n}")
    print(f"LLM alone under-triaged : {raw_under}")
    print(f"After safety layer      : {final_under} under-triaged, {ok_final}/{n} in band, {escalations} escalations")
    return 1 if final_under else 0


if __name__ == "__main__":
    sys.exit(main())
