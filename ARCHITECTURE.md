# ARCHITECTURE.md — Healthcare Appointment & Follow-up Manager

A senior-level deep-dive into the system: components, data model, request and
async flows, the concurrency proof, caching, failure modes, scaling, security,
observability, and the trade-offs behind each decision. For the tight ≤800-word
summary of the four graded problems, see [DESIGN.md](DESIGN.md). For plain-language explanations, per-role guides, the safety case, operations, the data model and generated API/configuration references, see the **[docs/ index](docs/README.md)**.

---

## 1. Component overview

One codebase runs as three process roles (web / worker / beat) plus Redis and a
SQL database. The web tier serves both the JSON API and the Jinja pages —
a single deployable service, no separate SPA.

```mermaid
flowchart TB
  subgraph Client
    B["Browser — Jinja pages + JavaScript"]
    API["API clients — Bearer JWT"]
  end

  subgraph Web["Web tier (FastAPI + Uvicorn, N workers)"]
    R["Routers: auth · doctors · appointments · visits · workflow · profile · ai · clinical · payments · documents · admin (+ops, settings) · printables · integrations · pages · health"]
    S["Services: booking · llm (+safety) · prescribing · drugdb · vitals · coding · waitlist · followups · walkin · payments · reminders · email · calendar · runtime_settings"]
    I["Infra: cache · locks · idempotency · ratelimit"]
  end

  subgraph Async["Async tier (Celery)"]
    W["Worker — email/calendar/reminders/holds tasks"]
    BEAT["Beat — periodic scheduler"]
  end

  DB[("SQL DB — SQLite dev / Postgres prod")]
  RED[("Redis — broker · cache · locks · idempotency · rate limit")]

  EXT_LLM["Gemini API (LLM)"]
  EXT_MAIL["SMTP / SendGrid"]
  EXT_CAL["Google Calendar API"]

  B --> R
  API --> R
  R --> S --> DB
  S --> I --> RED
  S -- "enqueue" --> RED
  RED --> W
  BEAT -- "schedules" --> RED
  W --> DB
  W --> EXT_MAIL
  W --> EXT_CAL
  S --> EXT_LLM
```

Every dependency outside the DB is optional at runtime: Redis, the LLM, email
and calendar all have graceful fallbacks (see §6), so the same code runs with
zero external infrastructure locally and at full topology in production.

## 2. Layering

```
routers/      HTTP + validation + RBAC + CSRF; no business logic
services/     domain logic (booking, llm/, prescribing, drugdb, vitals, coding, waitlist, followups, walkin,
              payments, data_rights, runtime_settings, reminders, email, calendar, events, accounts)
data/         curated starter reference data (drugs, interaction rules, ICD-10) loaded into the database
infra/        cross-cutting Redis helpers (cache, locks, idempotency, ratelimit)
models.py     SQLAlchemy 2.0 ORM (Mapped/mapped_column)
database.py   engine + SessionLocal + Base + portable UTCDateTime, built from DATABASE_URL
tasks/        thin Celery wrappers that call services/
```

Routers stay thin; all invariants live in `services/booking.py` so they hold
regardless of whether a call arrives via API, a page form post, or a Celery
task.

## 3. Data model

> The original core is shown below. The system now has **27 tables**; see [docs/data-model.md](docs/data-model.md) for the full ER diagram, every table, constraints, data lifecycle and migrations.

```mermaid
erDiagram
  USERS ||--o| DOCTOR_PROFILES : "is (role=doctor)"
  DOCTOR_PROFILES ||--o{ DOCTOR_WORKING_HOURS : has
  DOCTOR_PROFILES ||--o{ DOCTOR_LEAVES : has
  DOCTOR_PROFILES ||--o{ SLOTS : owns
  SLOTS ||--o| APPOINTMENTS : "reserved by"
  USERS ||--o{ APPOINTMENTS : "booked by (patient)"
  APPOINTMENTS ||--o{ SUMMARIES : "has LLM"
  APPOINTMENTS ||--o{ PRESCRIPTIONS : produces
  PRESCRIPTIONS ||--o{ MEDICATION_REMINDERS : schedules
  USERS ||--o| GOOGLE_CREDENTIALS : "may connect"
  APPOINTMENTS ||--o{ EMAIL_OUTBOX : "may reference"
```

Key design points:

- **`slots` vs `appointments`** — inventory/concurrency separated from clinical
  record (see §5). `slots` carries `status`, `held_by`, `hold_expires_at`,
  `version`; `appointments` carries symptoms, notes, summaries, event IDs.
- **Unique constraints as invariants:** `slots(doctor_id, start_time)`,
  `appointments(slot_id)`, `doctor_leaves(doctor_id, leave_date)`,
  `email_outbox(dedupe_key)`, `medication_reminders(prescription_id,
  scheduled_at)` — each one makes an otherwise-racy operation idempotent.
- **Portability:** only portable column types; a custom `UTCDateTime`
  TypeDecorator stores tz-aware UTC on both SQLite and Postgres. No PG-only DDL,
  so SQLite tests exercise the same schema and the same code paths.
- **All timestamps are UTC** in the DB; working hours are interpreted in
  `CLINIC_TZ` via `zoneinfo` (DST-safe) only at slot-generation time.

## 4. Booking flow (two-phase hold)

```mermaid
sequenceDiagram
  participant P as Patient
  participant Web as Web (booking service)
  participant Redis
  participant DB
  participant LLM

  P->>Web: POST /hold {slot_id} [Idempotency-Key]
  Web->>Redis: SET lock:slot:{id} NX PX 5000   (fail-open if down)
  Web->>DB: UPDATE slots SET status='held',held_by,hold_expires WHERE id AND status='free'
  alt rowcount == 1
    Web->>DB: INSERT appointment (holding)
    Web-->>P: 201 {appointment_id}
  else rowcount == 0
    Web-->>P: 409 slot taken
  end
  Web->>Redis: release lock (Lua CAS-del)

  P->>Web: POST /{id}/symptoms {text}
  Web->>LLM: pre-visit prompt (timeout + try/except)
  LLM-->>Web: urgency/complaint/questions  (or deterministic fallback)
  Web->>DB: INSERT summary (ok | fallback)

  P->>Web: POST /{id}/confirm
  Web->>DB: UPDATE slots SET status='booked' WHERE id AND held_by=:p AND hold_expires>now
  alt rowcount == 1
    Web->>DB: appointment -> confirmed
    Web->>Redis: enqueue email + calendar tasks
    Web-->>P: 200 confirmed
  else rowcount == 0
    Web-->>P: 409 hold expired — re-pick
  end
```

## 5. Concurrency proof (why double-booking is impossible)

The reservation is a single conditional UPDATE:

```sql
UPDATE slots
   SET status='held', held_by=:p, hold_expires_at=:exp, version=version+1
 WHERE id=:id AND status='free';
```

- The database guarantees **row-level atomicity**: concurrent UPDATEs to the same
  row serialize. The row's `status` can equal `'free'` for exactly one of them;
  every other UPDATE sees `status='held'` and matches zero rows.
- `rowcount == 1` is therefore a **mutually-exclusive winner signal** — no read,
  compare, or second statement is involved, so there is no TOCTOU window.
- This holds on **both** SQLite (single-writer) and Postgres (row locks under
  `READ COMMITTED`) with **no `SELECT ... FOR UPDATE`** — the code is identical.
- **L1 Redis lock** only reduces wasted work under bursts (fast pre-rejection);
  it is never the guarantee and fails open.
- **L3 unique `(doctor_id, start_time)`** is the structural backstop.

Confirm / cancel / reschedule / expiry reuse the same pattern with different
`WHERE` guards, so every transition is race-safe by construction. Full analysis
of hold, confirm, leave, and outbox lives in [DESIGN.md](DESIGN.md).

## 6. Failure modes & degradation

| Dependency | Failure | Behaviour | Recovery |
|---|---|---|---|
| **LLM (Gemini)** | no key / timeout / API error / bad schema | Deterministic keyword urgency + templated summary; stored `status='fallback'` | Automatic next call; booking never blocked |
| **Email** | SMTP/provider down | Row stays `pending`/`failed`, retried up to `max_attempts`, then `dead` | Beat sweep; a row is claimed before sending (at-least-once) |
| **Calendar** | OAuth unconfigured/revoked | Logged no-op / mark disconnected; surfaced to user | Reconnect via OAuth; task retried |
| **Redis** | down | Cache no-op (DB fallback), lock fails open, rate-limit fails open, idempotency no-op | CAS + unique indexes keep correctness |
| **Celery broker** | down | Eager mode runs inline; or tasks queue when broker returns | `broker_connection_retry_on_startup` |
| **Web worker crash** | mid-hold | Hold expires via Beat sweep → slot returns to `free` | 60s expiry job |

The invariant: **loss of any non-DB dependency degrades a feature, never the
core booking correctness.**

## 7. Async & scheduled work (Celery)

Task modules: `tasks/email.py`, `tasks/calendar.py`, `tasks/reminders.py`,
`tasks/holds.py`. Beat schedule (from `app/celery_app.py`; full table with notes in [docs/operations.md §6](docs/operations.md#6-background-jobs)):

| Job | Task | Cadence | Purpose |
|---|---|---|---|
| Expire stale holds | `holds.expire` | 60s | Return abandoned `held` slots to `free`, appt→`expired` |
| Sweep email outbox | `email.sweep` | 120s | Re-drive `pending`/`failed` outbox rows |
| Extend reminders | `reminders.extend` | daily 01:30 UTC | Schedule further doses of long prescriptions |
| Medication reminders | `reminders.medications` | 60s | Dispatch due medication reminders |
| Appointment reminders | `reminders.appointments` | 300s | Upcoming-visit reminders |
| Generate slot window | `slots.generate` | daily 02:15 UTC | Roll the `SLOT_WINDOW_DAYS` horizon forward |
| Extend medicine reminders | `reminders.extend` | daily 03:00 UTC | Materialise the next 30 days for long prescriptions |
| Follow-up reminders | `followups.dispatch` | hourly :05 | due−2 d / due / +3 d / +7 d, then escalate to the doctor |
| Nudge unapproved AI drafts | `summaries.nudge` | hourly :20 | One email per doctor per day |

Celery is configured `acks_late` + `reject_on_worker_lost` + `prefetch=1` so a
worker crash re-queues rather than drops a task; `worker_max_tasks_per_child`
caps memory creep.

## 8. Caching (cache-aside + versioned invalidation)

Doctor search, doctor profile+hours, and available-slot lists are cached with a
per-doctor **version counter** embedded in the key. Any booking/cancel/leave/
hours change calls `bump_doctor_version`, which atomically invalidates every
derived key in **O(1)** without key scanning. Short TTLs are a backstop. All
cache reads/writes are wrapped so a Redis outage falls through to the DB
transparently — correctness never depends on the cache.

## 9. Scaling & capacity

- **Web tier is stateless** → scale horizontally (more uvicorn workers /
  replicas behind a load balancer). Because the booking guarantee is a DB CAS
  and *not* an in-process or single-Redis lock, adding web replicas needs no
  coordination.
- **Workers scale horizontally**; **Beat is a singleton** (one scheduler) — the
  standard Celery topology.
- **DB is the source of truth and the scaling pinch point.** Availability reads
  are served from cache; writes are single-row CAS (cheap). Read replicas can
  absorb availability reads if needed; the write path stays on primary.
- **Redis** can be scaled/replicated independently; losing it degrades speed,
  not correctness.
- Hot paths are indexed: `slots(doctor_id, start_time)` for availability,
  `slots(status, hold_expires_at)` for the expiry sweep,
  `email_outbox(status, scheduled_at)` for the outbox sweep.

## 10. Security

- **AuthN:** JWT (PyJWT, HS256). Browser pages use an **httpOnly cookie**; API
  clients use `Authorization: Bearer`. Passwords hashed with **bcrypt**.
- **AuthZ:** `require_role(...)` dependency enforces patient/doctor/admin RBAC;
  admin routes carry a router-level guard.
- **CSRF:** double-submit token on cookie-authenticated form posts. **Bearer
  requests are CSRF-exempt** (no ambient cookie to abuse) — this is why API and
  tests use Bearer.
- **Secrets at rest:** Google OAuth **refresh tokens are Fernet-encrypted**; the
  Fernet key derives from `SECRET_KEY` when unset so the app runs out-of-the-box,
  and is set explicitly in production. No secrets are committed — everything is
  env-driven (`.env.example` documents every key with safe defaults).
- **Abuse controls:** Redis token-bucket **rate limiting** on login/register/
  booking (fails open if Redis is down).
- **Input validation** via Pydantic v2 schemas at the router boundary.
- **Session control, lockout, reset, production guard, audit:** added later — see the addenda below and [docs/clinical-safety.md §6](docs/clinical-safety.md#6-privacy-and-accountability). Access control is verified by a test that probes every endpoint as every role ([docs/api-reference.md](docs/api-reference.md)).

## 11. Observability

- **Structured JSON logging** with a per-request **correlation ID**
  (`X-Request-ID`, generated if absent and echoed back), plus method/path/status/
  duration on every request.
- **Health endpoints:** `/healthz` (liveness) and `/readyz` (readiness — checks
  DB and Redis) for container orchestration and load-balancer probes.
- LLM calls persist `provider`, `model`, `prompt`, `raw_output`, `latency_ms`,
  and `status` per summary — a full audit trail of every AI output.

## 12. Trade-offs & alternatives considered

| Decision | Chosen | Alternatives | Why |
|---|---|---|---|
| Double-booking | Lock-free CAS on `slots` | `SELECT FOR UPDATE`; PG advisory locks; `SERIALIZABLE` | CAS is DB-agnostic (works on SQLite tests *and* Postgres), needs no long transaction, and the row-count is a clean verdict. FOR UPDATE is Postgres-centric and holds locks; advisory locks are PG-only; SERIALIZABLE adds retry complexity. |
| Availability | Materialized `slots` rows | Compute free times on the fly from working hours | A row per slot gives a natural CAS target, an audit trail, and O(1) unique-constraint idempotency. Pure computation has no lockable unit. |
| Booking UX | Two-phase hold | Immediate atomic book | A hold reserves the slot while the patient fills symptoms + reviews the AI summary, so they never lose it mid-flow; Beat expiry reclaims abandonment. |
| Notifications | Persist-then-send outbox | Send inline in the request | Durable, retryable, dedupe-keyed, at-least-once — survives provider outages and never blocks the request. |
| LLM | Provider protocol + deterministic fallback | Hard-depend on one vendor | Swap Gemini↔Anthropic via config; the app is correct even with no key. |
| Frontend | Jinja + plain JavaScript, one service | Separate SPA | Fewer moving parts, no CORS or build pipeline. |
| Migrations | Alembic + single `DATABASE_URL` | Separate schemas per engine | One schema definition, `render_as_batch` for SQLite ALTERs, identical models across dev and prod. |

## 13. Local vs. production topology

- **Zero-infra (dev/tests):** SQLite + `CELERY_TASK_ALWAYS_EAGER=true` (tasks run
  inline) + cache/lock/rate-limit no-op when Redis is absent + LLM fallback +
  console email. One `uvicorn` process; `pytest` runs the full suite on SQLite.
- **Full topology (`docker-compose up`):** Postgres + Redis + web (migrate → seed
  → uvicorn) + Celery worker + Celery beat. Set `GEMINI_API_KEY`, real
  `EMAIL_BACKEND`, and Google OAuth to light up live LLM, email and calendar.

The switch between them is entirely configuration — no code changes.


---

## Addendum — AI safety, workflow and compliance layer

This section documents what was added after the first version, and *why*. The
guiding principle: **the LLM drafts, deterministic code and a human decide.**

### 1. AI pipeline

```
patient text ──► sanitize (strip control chars, our own delimiter tags,
                 redact e-mail/phone) ──► system prompt + <patient_input> block
              ──► provider (timeout, circuit breaker) ──► structured JSON
              ──► reconcile with rule-based triage ──► persisted Summary row
```

| Concern | Mechanism | Where |
|---|---|---|
| Prompt injection | Untrusted text is sanitised and wrapped in delimited blocks; the system prompt says it is DATA | `llm/safety.py`, `llm/prompts.py` |
| Under-triage | `urgency = max(LLM, red-flag rules)`; rules are negation-aware ("no chest pain" ≠ red flag); an escalation is recorded (`escalated`, `red_flags`) | `safety.assess_urgency / reconcile_urgency` |
| Hallucinated medication | The medication schedule is **rendered from the doctor's structured prescription**, never from model text; the LLM is not asked for it | `base.render_medication_schedule` |
| Invented doses / medicines / diagnoses | Post-visit draft is validated against notes + prescription; a failing draft is replaced by the deterministic fallback and the problems are shown to the doctor | `safety.validate_postvisit_text` |
| Nobody reviewed it | Post-visit drafts are `pending`; the patient sees only `approved` text; the doctor can edit before approving; amendments create a new draft and keep the old one | `visits.py`, `Summary.approval_status` |
| Hung provider | `call_with_timeout` does not join the worker thread; a circuit breaker stops calling a failing provider for 60 s. "Not configured" is a state, not a failure | `base.py`, `assistant._guarded` |
| Wasted calls | `input_hash` skips regeneration for unchanged symptoms | `service.generate_previsit_summary` |
| Regression | 30 labelled triage cases gate CI (`tests/test_triage_eval.py`); `python -m tools.eval_llm` scores a live provider and reports how often the rules had to escalate it | `tests/eval/` |

Other AI helpers (all with the same guard rails and a safe fallback): specialty
recommendation (rules, no data leaves the server), Q&A grounded in the patient's
own *approved* record (emergency questions never reach the model; answers with
unsupported doses are rejected), shorthand→notes drafting (doctor reviews),
translation of the approved summary (rejected if it changes a number or the
list shape; English stays authoritative).

### 2. Workflow

* **Event log** (`appointment_events`) written in the same transaction as every
  state change → patient/doctor timeline, audit trail, analytics.
* **Visit completion is atomic**: LLM draft first (no write transaction open),
  then summary + CAS on `status='confirmed'` + prescriptions + reminders +
  follow-up in one commit. A crash cannot leave a "completed" visit without its
  prescriptions; two concurrent completions cannot both win.
* **Guard rails on booking**: no overlapping appointments for a patient, a cap on
  active appointments, cancellation cut-off (`late_cancel`), no-show with a grace
  period, check-in, teleconsult only where the doctor offers it.
* **Follow-up loop**: the doctor asks for a follow-up → a `follow_ups` row →
  reminders at due−2, due, +3, +7 days (one stage per run) → doctor is told once
  if never booked. Booking it links the follow-up; cancelling returns it to the
  pool; completing that visit closes it.
* **Waitlist**: a freed slot (cancel / hold expiry / leave removed) is *held* for
  the first matching waiting patient through the normal `hold_slot` CAS; an
  untaken offer lapses and passes to the next person.
* **Leave**: cancellation emails now include the nearest alternative slots (same
  doctor, then same specialisation); paid appointments are refunded.
* **Reminders**: whole-word frequency parsing (the old substring test matched
  "od" inside "food"), unparseable text is reported to the doctor, and reminders
  are materialised on a rolling 30-day window that a daily task extends.
* **Channels**: email always; SMS / WhatsApp (Twilio REST) for patients who opt in.

### 3. Security & compliance

* JWT carries `tv` (token version); bumping it on logout-all / password change /
  deactivation revokes every issued token. Password-reset tokens are single-use
  (they embed a fingerprint of the current hash) and are not valid as sessions.
* Per-account lockout (5 failures → 15 min) on top of the per-IP rate limit;
  unknown e-mails take the same time as wrong passwords; `forgot` always answers 200.
* `production_problems()` makes the app **refuse to start** with `ENV=production`
  and a default secret, DEBUG on, insecure cookies, SQLite, the demo admin
  password, or the mock payment provider.
* Append-only `audit_log` for clinician reads of patient data (brief, documents),
  approvals and amendments; browsable by admins.
* Uploads: type decided by magic bytes, size-capped, random storage keys, served
  with `nosniff` + `sandbox`; only the owner and treating doctors can read them.
* Payments: server-side HMAC verification of checkout and webhook, idempotent
  orders, refunds by policy (clinic cancellations always; patient cancellations
  unless late). The browser is never trusted.

### 4. Known limitations (deliberately not built)

Multi-clinic tenancy, two-way calendar busy-time sync, booking on behalf of a
patient by front-desk staff, e-mail address verification, per-patient time zones,
patient check-in questionnaires between visits, and an admin settings UI
(settings are environment variables). The AI features have been exercised with the
deterministic fallback and fakes in CI; a live-provider run needs an API key
(`python -m tools.eval_llm`). The UI pages were verified for rendering and JS
syntax, not in a real browser.

### Addendum 2 — closing the real-life gaps

| Gap | What was built |
|---|---|
| Typos / Hinglish / Hindi in symptoms | Rule matcher snaps near-miss words onto the rule vocabulary (first letter must match; real words like "breast" are protected), has Hinglish and Devanagari red-flag and negation patterns, and scopes negation to the next 4 words (so "no appetite … now severe chest pain" is still High). 28 held-out cases (`ROBUST_CASES`) were run *before* tuning: 24/28 first pass, then fixed to 28/28. They are author-written, so treat the score as optimistic. |
| Prescribing safety | `services/prescribing.py`: allergy by name and drug class, penicillin→cephalosporin cross-reactivity warning, a small high-confidence interaction table (also checked against the patient's current medicines), duplicate/class-duplicate detection. A *block* needs an explicit reason from the doctor; the override is audited. Advisory, not a drug database. |
| Legal prescription | Doctor registration number + qualifications (admin-managed) printed with a signature line; the printout says plainly when the number is missing. |
| Consent & data rights | AI processing needs patient opt-in (`REQUIRE_AI_CONSENT`); without it a deterministic offline check is used. Patient can restrict history to the treating doctor, export all their data (JSON) and delete the account (clinical rows retained de-identified; documents, profile, family, queued messages erased). |
| Partial-day absence | `doctor_blocks`: cancels only overlapping visits, blocks only that window, slot generation skips it, and removing a block or a leave never reopens slots another block/leave still covers. |
| Front desk | Walk-in/phone booking for existing, new, or no-email patients (counter payment recorded), queue token by arrival order, can book a slot that began minutes ago. |
| Money | Printable invoice with optional GSTIN/GST split and credit note on refund; revenue/refund figures in analytics. |
| Medicine reminders | Doses follow the patient's own routine; messages carry a signed one-tap "taken" link (GET only shows a button, POST records it, so mail scanners cannot mark doses taken). |
| Doctor approval | Draft summaries are nudged to the doctor after `SUMMARY_NUDGE_HOURS` (once per doctor per day). |
| Governance | Admin reads of patient lists are audited; the RBAC matrix is a permanent test (every endpoint must refuse anonymous callers; 20 endpoints have exact per-role expectations). |

### Addendum 3 — settings, drug knowledge base, clinical coding, vitals

**Admin settings (`/admin/settings`).** A *whitelist* of 17 operational settings (clinic name, booking rules,
AI approval/consent, GST, payments switch, …) with types, bounds and help text. Values are stored in
`app_settings`, applied by overriding the shared `settings` object, and re-synced into every web and Celery
process within 20 s — no restart. Secrets (`SECRET_KEY`, API keys, DB URL, cookie flags, `ENV`) are
deliberately not editable from the web. Saves are all-or-nothing, audited (`old -> new`), reversible
("reset to default"), and guarded (online payments cannot be enabled with the mock provider in production;
turning off doctor approval or AI consent asks for confirmation). A sync only touches keys that have/had a
database override, so it never clobbers environment values.

**Drug knowledge base.** `drugs` / `drug_brands` / `drug_interactions` tables, seeded at startup with a
*curated starter set* (141 generics with classes, Indian brands, common strengths, 42 interaction rules,
ATC codes where certain, adult daily ceilings only where the labelled maximum is unambiguous). **It is not a
complete formulary** — complete data is loaded, not typed: `python -m app.refdata import-drugs file.csv`
or the admin "Drugs & codes" page (CSV from CDSCO/NLEM, RxNorm, WHO ATC; check each licence). The prescribing
check resolves brands to generics (Dolo and Crocin are the same drug; Augmentin is a penicillin), checks
allergies by name and class, interactions (major/contraindicated need a reasoned override, moderate warns),
the daily ceiling, duplicates, and *says so* when a medicine is unknown to the database.

**Clinical coding.** ICD-10 starter list (225 common codes) with search; any well-formed code can still be
recorded with the doctor's own title, so a partial list never blocks care. Diagnoses are validated *before*
anything is written, saved in the same transaction as the visit, fed to the AI draft as grounded context,
released to the patient only with the approved summary, printed on the prescription, exported with the
patient's data and aggregated in analytics (top primary diagnoses). The full ICD list is imported the same way
as drugs.

**Vitals.** Plausibility-checked entry (Fahrenheit typed into a Celsius field, diastolic ≥ systolic, etc. are
rejected), severity flags from advisory adult reference limits (children are judged on temperature, SpO₂ and
glucose only), staff/doctor entry on confirmed visits, patient self-reports (labelled, with urgent advice for
critical values), trend series, previous-visit comparison in the doctor's brief. **Critical readings email the
doctor immediately** (deduplicated) and show on the desk board and schedule.
