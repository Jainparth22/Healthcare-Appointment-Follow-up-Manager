# How the system works

A plain-language walkthrough of what happens, in what order, and why. If you are new to the project, read this first; the other documents go deeper on one topic each ([index](README.md)).

## 1. The idea in one paragraph

A clinic needs four things to run smoothly: **patients can book without clashing**, **doctors see who is coming and why**, **what the doctor decides reaches the patient clearly**, and **nothing is forgotten afterwards** (medicines, follow-ups). This app does all four, and treats AI as a *drafting assistant* whose output is checked by rules and approved by a doctor — never as the decision-maker.

```mermaid
flowchart LR
  P["Patient<br/>books, describes symptoms,<br/>gets summary + reminders"] --> APP
  D["Doctor<br/>sees brief, records vitals/notes,<br/>prescribes, approves summary"] --> APP
  F["Front desk<br/>walk-ins, check-in,<br/>no-shows, vitals"] --> APP
  A["Admin<br/>doctors, leave, settings,<br/>drug/ICD data, analytics, audit"] --> APP
  APP["Web app (FastAPI)<br/>one codebase, one database"] --> DB[("Database")]
  APP -. optional .-> R[("Redis")]
  APP -. optional .-> AI["AI service"]
  APP -. optional .-> M["Email / SMS / WhatsApp"]
  APP -. optional .-> G["Google Calendar"]
```

Every dotted dependency is **optional**: the app runs with only a database, and degrades to safe fallbacks if an optional service is missing or down (§7).

## 2. Who can do what

| Role | Can | Cannot |
|---|---|---|
| **Patient** | Book, reschedule, cancel; manage profile, family, documents; use the waitlist; read their released summaries; track medicines; ask AI about *their own* visit; export or delete their data | See anyone else's data; see an AI summary before the doctor releases it |
| **Doctor** | See own schedule and briefs; record vitals; complete visits (notes, diagnoses, prescriptions); approve/edit AI summaries; see own follow-ups | Open another doctor's visit; change clinic settings |
| **Front desk (staff)** | Book walk-in/phone patients; check in; mark no-shows; record vitals; see today's list | See clinical notes, summaries or settings |
| **Admin** | Manage doctors, hours, leave and absences; create front-desk accounts; edit clinic settings; load drug/ICD data; view analytics and the audit log | Edit secrets from the web (keys, passwords, database) |

Roles are enforced on every endpoint, and *ownership* is enforced inside handlers too. The measured matrix is in the [API reference](api-reference.md) and is a permanent test.

## 3. A patient's journey, step by step

```mermaid
sequenceDiagram
  autonumber
  participant P as Patient
  participant S as System
  participant Dr as Doctor
  P->>S: Register, fill health profile, choose AI consent
  P->>S: Find a doctor (or describe symptoms → suggested specialty)
  P->>S: Pick a slot → HOLD (10 min, adjustable)
  P->>S: Symptoms + optional intake (duration, severity, meds, allergies)
  S-->>P: Pre-visit summary: urgency = max(AI, safety rules); emergency banner if High
  alt doctor has a fee and payments are on
    P->>S: Pay (server-verified)
  end
  P->>S: CONFIRM → email + calendar event
  S-->>P: Reminder 24h before (email, optional SMS/WhatsApp)
  Note over S: Visit day: desk checks in, records vitals (critical → doctor emailed at once)
  Dr->>S: Completes visit: notes, ICD diagnoses, prescriptions, optional follow-up
  S-->>Dr: Safety check (allergy / interaction / max dose) — override needs a reason
  S-->>Dr: AI draft of the patient summary (PENDING)
  Dr->>S: Reviews, edits, APPROVES
  S-->>P: Summary released (+ translation, printable prescription)
  S-->>P: Medicine reminders at the patient's own times, one-tap "taken"
  S-->>P: Follow-up reminders until booked (doctor told if never booked)
```

Details worth knowing:

1. **Hold, then confirm.** Choosing a slot reserves it for the hold time while the patient completes the form; the patient never loses a slot mid-form, and abandoned holds are released automatically. Two people clicking the same slot: exactly one wins, the other gets a clear "just taken" message — guaranteed by the database, not by timing luck ([ARCHITECTURE §5](../ARCHITECTURE.md)).
2. **Booking for family.** A patient can book for a child or parent; messages go to the account holder, the clinical context (allergies, age) belongs to the family member.
3. **Pre-visit AI summary.** Only if the patient consented. Without consent, or if the AI is slow or down, a deterministic rule-based check produces the same shape of result.
4. **Waitlist.** If no slot suits them, a patient joins a doctor's waitlist for a date range. When a slot frees up (cancellation, expired hold, leave removed), it is *held* for the first matching person, who has the hold time to confirm; otherwise it passes to the next.
5. **Visit summary** reaches the patient **only after the doctor approves** it. The medication schedule in it is built from the doctor's structured prescription, never from AI text.

## 4. The life of an appointment

```mermaid
stateDiagram-v2
  [*] --> holding: patient holds a slot
  holding --> confirmed: confirm (paid if a fee applies)
  holding --> expired: hold time runs out
  holding --> cancelled: patient / clinic cancels
  confirmed --> cancelled: patient (late? flagged) / admin / doctor leave or absence
  confirmed --> no_show: not checked in, grace period passed
  confirmed --> completed: doctor completes (atomic)
  completed --> [*]
```

Every transition is a single guarded database update ("only if it is still in the state I expect"), which is why concurrent requests cannot corrupt state. Each one also writes a row to the appointment **event log**, which powers the patient/doctor timeline and the audit trail.

| Slot state | Meaning |
|---|---|
| `free` | Bookable |
| `held` | Reserved for someone, expires |
| `booked` | Confirmed appointment |
| `blocked` | Doctor on leave or in a partial-day absence |

## 5. What "Complete visit" does (atomically)

When a doctor completes a visit, either **everything below is saved or nothing is**:

1. Validate diagnoses (ICD-10) and run the **prescribing safety check**. A serious finding (allergy, major interaction) returns `409` with the findings; the doctor can proceed only with a written reason, which is audited.
2. Ask the AI for a patient-friendly *draft* (outside any database transaction, so a slow AI never holds locks). Output is validated; a draft that invents doses, medicines or diagnoses is replaced by a safe fallback.
3. In **one transaction**: mark the appointment completed (only if still confirmed), store the draft as *pending*, save diagnoses, prescriptions and the medicine reminders, create the follow-up if requested.
4. The patient is notified only when the doctor **approves** the draft (or immediately if the clinic turned approval off). Drafts waiting more than 4 hours (configurable) trigger a daily nudge email to the doctor.

## 6. What runs in the background

| Job | Every | Why |
|---|---|---|
| Release expired holds | 60 s | Abandoned slots return to free; waitlist is offered them |
| Send / retry queued messages | 120 s | Email, SMS, WhatsApp are written to an outbox first, then delivered with retries |
| Medicine reminders | 60 s | Send doses that are due |
| Appointment reminders | 5 min | 24-hour heads-up |
| Extend medicine reminders | daily 03:00 | Long courses keep getting their next 30 days of reminders |
| Follow-up reminders | hourly :05 | Heads-up, due, +3 days, +7 days; then tell the doctor |
| Nudge unapproved drafts | hourly :20 | One email per doctor per day |
| Generate slots | daily 02:15 UTC | Keep the booking window rolling forward |

With `CELERY_TASK_ALWAYS_EAGER=true` (the default) these run inline without a worker, which is why the app works on a laptop with nothing installed.

## 7. When things go wrong

| Situation | What the system does |
|---|---|
| AI is slow, down, unconfigured, or the patient did not consent | Deterministic offline check; the summary is marked as fallback; nothing blocks |
| AI repeatedly fails | A circuit breaker stops calling it for a minute, so users do not wait on timeouts |
| AI draft contains an invented dose / medicine | Rejected; safe fallback used; problems shown to the doctor |
| Email/SMS provider down | Message stays in the outbox, retried up to 5 times, then dead-lettered where admins can see it |
| Redis down | Cache, locks, rate limits, idempotency quietly turn off; booking stays correct because the database enforces it |
| Two patients take the same slot | One succeeds, the other gets `409` |
| Patient double-clicks "Book" | Recognised as their own hold, not an error |
| Doctor goes on leave / has a partial absence | That day's (or window's) bookings are cancelled, paid ones refunded, patients emailed with the nearest alternative slots |
| Hold expires mid-form | Clear message; slot returns to the pool |
| Payment cannot be verified | Booking is not confirmed; the browser is never trusted for payment |
| A refund call fails | The payment stays *paid* so an operator can retry — it is never marked refunded blindly |
| Worker crashes mid-task | Task is re-queued (acks-late); idempotent keys prevent duplicates |
| Admin sets a bad setting | Validated against bounds; all-or-nothing; a corrupt stored value falls back to the default |
| Production started with unsafe config | The app refuses to start and says why |

## 8. Where the AI is (and is not) used

| Feature | AI role | Safety net |
|---|---|---|
| Pre-visit summary | Drafts urgency, complaint, questions | Urgency can only be *raised* by rules; consent required |
| Post-visit summary | Drafts plain-language text | No medicines from AI; validated; **doctor approves** |
| Translation | Translates the approved text | Rejected if numbers or list shape change; English stays authoritative |
| "Ask about my visit" | Answers from the patient's own approved record | Emergency questions never reach the model; unsupported doses rejected |
| Note drafting | Tidies a doctor's shorthand | Doctor reviews before saving |
| Which specialty? | **None** — rule-based | Works offline; no data leaves the server |
| Prescription checks, vitals flags, triage rules | **None** — deterministic | Unit-tested |

Full detail, thresholds and limits: [clinical-safety.md](clinical-safety.md).

## 9. Glossary

- **Hold** — temporary reservation of a slot before confirmation.
- **CAS (compare-and-swap)** — a database update that succeeds only if the row is still in the expected state; the basis of double-booking prevention.
- **Outbox** — messages are saved first, then sent; guarantees retry and no duplicates.
- **Idempotency key** — a client-supplied token that makes a retried request return the original result.
- **Circuit breaker** — stops calling a failing service for a while.
- **Fallback** — the deterministic, offline alternative to an AI or external-service result.
- **Event log / audit log** — per-appointment history / who-read-or-changed-what record.
- **Consent (AI)** — patient's opt-in for their text to be processed by an external AI.
