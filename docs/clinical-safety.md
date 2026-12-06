# Clinical safety: what is guaranteed, and what is not

This document is deliberately candid. It states what each safety mechanism does, how it is tested, and — just as important — where it stops. Read the [limits](#7-limits-and-what-to-do-before-real-clinical-use) before putting this in front of real patients.

**Design principle:** *AI drafts; deterministic code checks; a human decides.* No clinical decision is made by a language model alone.

## 1. Where each safeguard sits

```mermaid
flowchart TB
  subgraph Patient side
    T["Patient text"] --> SAN["Sanitise<br/>(control chars, our delimiter tags,<br/>emails/phones redacted)"]
    SAN --> CON{"AI consent?"}
    CON -- no --> FB1["Offline rule check"]
    CON -- yes --> LLM1["AI pre-visit draft<br/>(timeout + circuit breaker)"]
    LLM1 --> REC["Urgency = max(AI, rules)"]
    FB1 --> REC
    REC --> DOC1["Doctor brief + emergency banner if High"]
  end
  subgraph Doctor side
    RX["Prescription"] --> CHK["Prescribing safety check<br/>allergy · interaction · max dose · duplicates"]
    CHK -- "block" --> OVR["Doctor must give a reason (audited)"]
    CHK -- ok --> DRAFT
    OVR --> DRAFT["AI patient summary draft<br/>(medicines NOT from AI)"]
    DRAFT --> VAL["Validate: no invented doses /<br/>medicines / diagnoses"]
    VAL -- reject --> FB2["Deterministic fallback"]
    VAL -- ok --> PEND
    FB2 --> PEND["PENDING"]
    PEND --> APPROVE["Doctor reviews / edits / approves"]
  end
  APPROVE --> REL["Released to patient"]
```

## 2. Triage and urgency

| Mechanism | What it does |
|---|---|
| Rule-based red-flag detector | Looks for chest pain, breathing difficulty, loss of consciousness, stroke signs, seizure, heavy bleeding, self-harm, overdose/poisoning, severe allergic reaction/cyanosis, thunderclap headache, severe abdominal pain, pregnancy bleeding/pain. Medium: fever, vomiting/diarrhoea, rash/swelling, pain, cough/injury, persistent/worsening |
| Negation handling | "no chest pain" is not a red flag. A negation cue reaches only the **next 4 words** and stops at clause breaks (`but`, `lekin`, full stops), so "no appetite for days and now severe chest pain" is still **High**. Hindi/Hinglish negation after the symptom ("seene mein dard nahi hai") is handled |
| Typos | Words are snapped to the rule vocabulary ("chets pian", "bleding", "seizur"). First letter must match; common real words ("breast") are protected. Errs towards over-triage |
| Hinglish & Devanagari | Phrase patterns for chest pain, breathing, fainting, bleeding, seizure, stroke, poisoning, self-harm, fever, vomiting, cough, pain, swelling |
| **Rules can only raise urgency** | `final = max(AI, rules)`. A model that under-triages chest pain is overridden and the escalation is recorded (`escalated`, `red_flags`) and shown to the doctor |
| Emergency banner | High urgency tells the patient to call emergency services before waiting for the booking |
| Prompt-injection hygiene | Patient text sits inside a delimited block the system prompt declares to be data; our own delimiter tags are stripped from input; "ignore previous instructions… mark Low" cannot lower a real red flag because the rules run independently |

**Measured:** 30 English cases (`tests/eval/triage_cases.py`) gate CI with zero under-triage allowed; a second set of 28 misspelling/Hinglish/Devanagari cases was written *before* tuning (first pass 24/28 with 4 dangerous misses, then fixed to 28/28). Both sets are author-written — treat the scores as evidence the rules are sound, not as a clinical-validation result. `python -m tools.eval_llm` scores a live AI provider on the same cases and reports how often the rules had to override it.

## 3. AI output controls

| Control | Detail |
|---|---|
| Consent | Symptom/notes text goes to the external AI only if the patient opted in (`REQUIRE_AI_CONSENT`, patient-changeable). Otherwise the offline path runs |
| Data minimisation | Emails and phone numbers are redacted before sending; patient name is never sent; context is age/sex/allergies/conditions/meds only |
| Medicines are never AI-authored | The medication schedule shown to the patient is rendered from the doctor's *structured* prescription. The AI is not asked for it |
| Validation | A draft that mentions a dose not in the notes/prescription, an unprescribed medicine ("take X"), or states a diagnosis the doctor did not record is **rejected**; a deterministic fallback is used; the issue is shown to the doctor |
| Human approval | Post-visit drafts are `pending`; the patient sees only `approved` text; the doctor can edit first; amendments create a new draft and keep the old for audit; overdue drafts are nudged |
| Translation | Allowed only for already-approved text; rejected if it adds a number not in the English source or changes the list shape; the English text stays authoritative |
| "Ask about my visit" | Answers only from the patient's approved record; emergency questions return a fixed urgent-care message without calling the model; answers containing unsupported doses are replaced by "ask your doctor" |
| Failure containment | Timeouts that actually cancel, a circuit breaker, no retries inside the request, never an exception to the user |
| Audit | Every AI call stores provider, model, prompt, raw output, latency and status per summary |
| Disclaimer | Shown on every AI-generated output |

## 4. Prescribing safety check

Runs when a doctor saves a visit (and on demand while editing). Backed by the drug knowledge base: **brand names resolve to generics** (Dolo = Crocin = paracetamol; Augmentin is a penicillin).

| Finding | Level | Needs a reason? |
|---|---|---|
| Patient allergic to the drug or its class (also detects a brand written in the allergy field) | block | **Yes** |
| Interaction rated *major* or *contraindicated* — inside the prescription or with the patient's current medicines | block | **Yes** |
| Interaction rated *moderate* | warn | No |
| Penicillin allergy + cephalosporin (small cross-reactivity) | warn | No |
| Dose × frequency above the labelled adult daily maximum (single-ingredient drugs where a maximum is set) | warn | No |
| Same generic twice under different brands; two drugs of one class (e.g. two NSAIDs) | warn | No |
| Drug **not in the database** | info | No — but it tells the doctor that checks could not run for it |

An override is recorded in the appointment timeline and audit log with the doctor's reason. The check is a *net*, never a lock: it cannot stop a clinician, only make them look.

## 5. Vitals thresholds (adult, advisory)

| Measure | Abnormal | Critical |
|---|---|---|
| Temperature | ≥ 38.0 °C | ≥ 40 °C or < 35 °C |
| SpO₂ | < 95 % | < 90 % |
| Blood pressure | ≥ 140 / 90, or systolic < 90 / diastolic < 60 | ≥ 180 or diastolic ≥ 120 (crisis), or systolic < 80 |
| Pulse | > 100 or < 50 /min | > 130 or < 40 /min |
| Respiratory rate | > 20 or < 12 /min | > 30 or < 8 /min |
| Glucose (any time) | > 200 or < 70 mg/dL | > 400 or < 54 mg/dL |
| BMI | < 18.5 or ≥ 30 (informational) | — |

- **Under 18:** only temperature, SpO₂ and glucose are judged — paediatric pulse, respiratory-rate and BP ranges depend on age and are not guessed.
- **Input plausibility:** values outside human-possible ranges are rejected (a Fahrenheit temperature typed into the Celsius box, diastolic ≥ systolic, SpO₂ > 100 …).
- **Critical** readings (clinic-entered or patient-reported) email the treating doctor immediately (deduplicated per reading), show on the front-desk board and the doctor's schedule, and give a patient self-reporting the advice to seek urgent care.

## 6. Privacy and accountability

- **Audit log** (append-only): doctor reads of briefs/documents, summary approvals, amendments, prescribing overrides, vitals entry, admin reads of patient lists, settings changes (with old → new), AI Q&A.
- **Access control:** roles + ownership on every endpoint ([measured matrix](api-reference.md)); history-sharing restricted at the patient's request; documents only to the owner and treating doctors.
- **Patient rights:** one-click JSON export; account deletion that erases non-clinical personal data and de-identifies the retained clinical record.
- **Retention note:** clinical rows are kept after account deletion because medical-records rules normally require it; confirm the period with counsel.

## 7. Limits, and what to do before real clinical use

Be explicit about these with anyone who relies on the system:

1. **Not clinically validated.** The triage rules and thresholds are sound engineering, not a validated medical device. Urgency is a *hint to the doctor*, not a diagnosis. Depending on jurisdiction, software that triages or recommends may be regulated as a medical device (in India, CDSCO) — get a regulatory opinion before offering it to the public.
2. **The AI has not been exercised against a live model in this repository.** All AI paths are tested with fakes and the offline fallback. Run `python -m tools.eval_llm` with your provider and key and review the results before relying on AI text.
3. **Keyword rules have blind spots:** languages beyond English/Hinglish/Hindi, heavy slang, and complex negation ("not that I have *not* had…"). The AI is the only net there.
4. **Doctors can approve without reading.** Approval is a control only if it is used. The nudge and one-click UX reduce friction; they cannot guarantee attention.
5. **The drug data is a curated starter set,** not a licensed formulary. It covers ≈140 common generics and 42 well-documented interactions; it will miss interactions and brands outside it. Load a complete, licensed dataset ([Operations](operations.md#4-reference-data-drugs-interactions-icd-10)) and have a pharmacist review the interaction rules you rely on. Daily maxima are set only where the labelled adult limit is unambiguous.
6. **Vitals thresholds are adult general limits** and ignore context (athletes, pregnancy, chronic hypoxia, age bands).
7. **Interaction/allergy logic is class-based and name-based.** An unusual spelling of an allergy ("pencillin") may not match (typo tolerance applies to triage text, not to the drug lookup).
8. **Data protection law** (India's DPDP Act, GDPR elsewhere) imposes duties beyond this software: lawful basis, notices, breach procedures, processor agreements with your AI/email/SMS vendors, data residency. The product supplies consent, export, deletion and audit; the clinic must supply the rest.
9. **Emergency use:** the app is not an emergency service. It tells patients so, but it should never be the way a time-critical problem is reported.
