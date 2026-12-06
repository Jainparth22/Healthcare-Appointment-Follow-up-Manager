"""Prescribing safety checks run BEFORE a visit is completed.

Backed by the drug knowledge base (``services.drugdb``): brand names resolve to
their generic, so "Dolo" and "Crocin" are recognised as the same drug and
"Augmentin" as a penicillin.

* **Allergy**: recorded allergies (profile / dependent / this visit's intake) vs
  each medicine, by name and by drug class, plus penicillin->cephalosporin
  cross-reactivity.
* **Interactions**: rules from the knowledge base, checked inside the prescription
  and against the patient's current medicines. *major / contraindicated* need an
  acknowledgement; *moderate* is a warning.
* **Daily ceiling**: dose x frequency vs the labelled adult maximum, where known.
* **Duplicates**: the same generic twice (any brand), or two drugs of one class.
* **Unknown drugs**: said out loud (level ``info``) because it means the checks
  above could not run for that medicine.

Advisory, not a substitute for clinical judgement: a ``block`` must be
acknowledged with a reason (audited), it never silently stops a clinician.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from sqlalchemy.orm import Session

from ..models import Appointment
from . import drugdb, health_context

# Families an *allergy* applies to as a whole (an allergy to one named NSAID or
# opioid does not mean every NSAID/opioid, so those are excluded here).
ALLERGY_FAMILIES = {"penicillin", "sulfonamide", "cephalosporin", "macrolide", "fluoroquinolone", "tetracycline"}
# words people write in an allergy field -> class
ALLERGY_ALIASES = {
    "penicillins": "penicillin", "sulfa": "sulfonamide", "sulpha": "sulfonamide", "sulfur drugs": "sulfonamide",
    "nsaids": "nsaid", "painkillers": "nsaid", "cephalosporins": "cephalosporin", "macrolides": "macrolide",
    "quinolones": "fluoroquinolone", "opiates": "opioid", "opioids": "opioid", "tetracyclines": "tetracycline",
}
_DUP_CLASSES = {"nsaid", "ssri", "opioid", "macrolide", "fluoroquinolone", "cephalosporin", "penicillin",
                "ppi", "statin", "benzodiazepine", "ace-inhibitor", "arb", "sulfonylurea", "antihistamine"}
_BLOCKING = {"contraindicated", "major"}


@dataclass
class Finding:
    level: str  # "block" (needs acknowledgement) | "warn" | "info"
    kind: str   # allergy | cross_reactivity | interaction | duplicate | max_dose | unknown_drug
    medication: str
    message: str

    def as_dict(self) -> dict:
        return asdict(self)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z-]{2,}", (text or "").lower()))


def _allergy_profile(idx: drugdb.Index, allergy_text: str) -> tuple[set[str], set[str]]:
    """(drug classes the patient is allergic to, specific drug words)."""
    text = (allergy_text or "").lower()
    classes: set[str] = set()
    words = _words(text)
    for alias, cls in ALLERGY_ALIASES.items():
        if alias in text:
            classes.add(cls)
    for cls in idx.all_classes:
        if cls in text:
            classes.add(cls)
    # an allergy written as a drug or brand ("Augmentin", "amoxicillin") -> its family
    for part in re.split(r"[,;\n/]| and ", text):
        info = idx.resolve(part)
        if info:
            classes |= set(info.classes) & ALLERGY_FAMILIES
            words |= set(info.key.split())
    return classes, words - {"allergy", "allergic", "reaction", "rash", "hives", "drug", "drugs", "tablet"}


_DOSE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|g|mcg)\b", re.I)


def _mg(dosage: str | None) -> float | None:
    m = _DOSE.search(dosage or "")
    if not m:
        return None
    v = float(m.group(1))
    return v * 1000 if m.group(2).lower() == "g" else v / 1000 if m.group(2).lower() == "mcg" else v


def _doses_per_day(freq: str | None) -> int | None:
    from . import reminders

    f = (freq or "").lower()
    m = re.search(r"every\s+(\d+)\s*(?:hours?|hrs?|h)\b", f) or re.search(r"\bq\s*(\d+)\s*h\b", f)
    if m:
        return max(1, 24 // max(1, int(m.group(1))))
    times, ok = reminders.parse_frequency(freq)
    return len(times) if ok and times else None  # PRN / unparseable -> unknown


def check(db: Session, appt: Appointment, prescriptions: list) -> list[Finding]:
    """``prescriptions`` are objects with ``medication_name`` (and optionally ``dosage`` / ``frequency``)."""
    idx = drugdb.index(db)
    ctx = health_context.subject_context(db, appt)
    intake_allergies = ""
    if appt.intake_json:
        import json

        try:
            intake_allergies = json.loads(appt.intake_json).get("allergies", "") or ""
        except ValueError:
            pass
    allergic_classes, allergy_words = _allergy_profile(
        idx, " ".join(filter(None, [ctx.get("allergies"), intake_allergies]))
    )
    findings: list[Finding] = []
    infos = []

    for p in prescriptions:
        name = p.medication_name
        info = idx.resolve(name)
        cls = idx.classes_of(name)
        infos.append((p, info, cls))
        direct = (allergic_classes & cls) | {w for w in allergy_words if len(w) >= 4 and w in cls}
        if direct:
            findings.append(Finding("block", "allergy", name,
                                    f"Patient is recorded as allergic to {', '.join(sorted(direct))}."))
        elif "penicillin" in allergic_classes and "cephalosporin" in cls:
            findings.append(Finding("warn", "cross_reactivity", name,
                                    "Penicillin allergy: cephalosporins have a small cross-reactivity risk."))

    # interactions inside the prescription and with the patient's current medicines
    pool = [(p.medication_name, cls) for p, _i, cls in infos]
    current = idx.classes_of_text(ctx.get("current_medications") or "")
    if current:
        pool.append(("current medicines", current))
    seen: set[tuple[str, str]] = set()
    for i, (n1, c1) in enumerate(pool):
        for n2, c2 in pool[i + 1:]:
            for a, b, sev, msg in idx.rules:
                if (a in c1 and b in c2) or (a in c2 and b in c1):
                    key = tuple(sorted((n1, n2)))
                    if key in seen:
                        continue
                    seen.add(key)
                    findings.append(Finding("block" if sev in _BLOCKING else "warn", "interaction",
                                            f"{n1} + {n2}", msg))

    # daily ceiling
    for p, info, _cls in infos:
        if info and info.max_daily_mg and not info.combo:
            dose, n = _mg(getattr(p, "dosage", None)), _doses_per_day(getattr(p, "frequency", None))
            if dose and n and dose * n > info.max_daily_mg:
                findings.append(Finding(
                    "warn", "max_dose", p.medication_name,
                    f"{dose:g} mg x {n}/day = {dose * n:g} mg/day exceeds the usual adult maximum of "
                    f"{info.max_daily_mg} mg/day for {info.generic}."))

    # duplicates: same generic under any brand, or two of one class
    by_generic: dict[str, str] = {}
    class_seen: dict[str, str] = {}
    for p, info, cls in infos:
        gkey = info.key if info else re.sub(r"[^a-z]", "", p.medication_name.lower())
        if gkey and gkey in by_generic:
            findings.append(Finding("warn", "duplicate", p.medication_name,
                                    f"{p.medication_name} is the same medicine as {by_generic[gkey]} (listed twice)."))
            continue
        by_generic[gkey] = p.medication_name
        for c in cls & _DUP_CLASSES:
            if c in class_seen and class_seen[c] != p.medication_name:
                findings.append(Finding("warn", "duplicate", p.medication_name,
                                        f"Two {c} medicines are prescribed ({class_seen[c]} and {p.medication_name})."))
            class_seen.setdefault(c, p.medication_name)

    # be honest about what could not be checked
    for p, info, _cls in infos:
        if info is None:
            findings.append(Finding("info", "unknown_drug", p.medication_name,
                                    "Not found in the drug database, so allergy and interaction checks could not run for it."))
    return findings
