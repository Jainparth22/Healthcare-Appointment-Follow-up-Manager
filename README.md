## Live Deploy Link - https://hcv-parth.up.railway.app/

# Healthcare Appointment & Follow-up Manager

A clinic platform with **patient, doctor, front-desk and admin** portals that covers the whole care loop:
book → pre-visit summary → visit (vitals, diagnosis, prescription with safety checks) → doctor-approved
patient summary → medicine and follow-up reminders.

- **Booking that cannot double-book** — two people clicking the same slot: exactly one wins, guaranteed by the database. Holds, waitlist, walk-ins, partial-day absences, leave handling with refunds and alternative slots.
- **AI that drafts, rules that check, doctors that decide** — urgency is `max(AI, safety rules)` (typo-, Hinglish- and negation-aware); the AI never writes the medication schedule; summaries reach patients only after the doctor approves them; patients opt in to AI processing.
- **A prescribing safety net** — allergy, drug-class, interaction, daily-maximum and duplicate checks backed by an extendable drug knowledge base (brand → generic); overrides need a reasoned, audited note.
- **Clinical records** — ICD-10 diagnoses, validated vitals with critical-value alerts, printable prescription (registration number) and invoice.
- **Run by the clinic, not by developers** — live admin settings, drug/ICD imports, analytics, audit log, patient data export and deletion.
- **Runs anywhere** — zero-infrastructure on a laptop (SQLite, inline tasks, offline AI fallback) up to Postgres + Redis + Celery in production; every optional service degrades safely.

- **Backend:** FastAPI + Uvicorn (JSON API + Jinja2 pages in one service) · SQLAlchemy 2.0 + Alembic (SQLite dev/tests · Postgres prod)
- **Async:** Redis + Celery (worker + Beat) — optional; tasks run inline without it
- **AI:** Gemini or Claude behind a provider interface, always with a deterministic fallback

> ### Documentation
> | | |
> |---|---|
> | **[docs/how-it-works.md](docs/how-it-works.md)** | Start here: the system in plain language, with diagrams |
> | [docs/user-guide.md](docs/user-guide.md) | Step-by-step for patients, doctors, front desk, admins |
> | [docs/clinical-safety.md](docs/clinical-safety.md) | What the AI and safety checks guarantee — and their limits |
> | [docs/operations.md](docs/operations.md) | Deploy, upgrade, monitor, troubleshoot |
> | [docs/configuration.md](docs/configuration.md) · [docs/api-reference.md](docs/api-reference.md) | Every setting · every endpoint and who can call it *(generated, test-enforced)* |
> | [docs/data-model.md](docs/data-model.md) · [docs/testing.md](docs/testing.md) | The 27 tables · what is tested and what is not |
> | [ARCHITECTURE.md](ARCHITECTURE.md) · [DESIGN.md](DESIGN.md) | Engineering deep-dive (concurrency proof, failure modes, trade-offs) · ≤800-word design summary |
> | [docs/README.md](docs/README.md) | Index and reading orders |

---

## Quickstart — zero external infrastructure

No Redis, no Postgres, no API keys required. Uses SQLite, runs Celery tasks
inline, prints email to the console, and uses the LLM fallback.

```bash
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
alembic upgrade head        # or skip — SQLite auto-creates tables on startup
python -m app.seed          # demo admin, doctor, patient, front desk + a bookable slot window
uvicorn app.main:app --reload
```

Open:

- **App:** http://localhost:8000/ (login / register)
- **API docs (Swagger):** http://localhost:8000/docs
- **Readiness:** http://localhost:8000/readyz

### Demo accounts (from `python -m app.seed`)

| Role    | Email                 | Password       | Lands on |
|---------|-----------------------|----------------|----------|
| Admin   | `admin@clinic.test`   | `admin12345`   | `/admin` (+ `/admin/settings`, `/admin/reference`) |
| Doctor  | `dr.rao@clinic.test`  | `doctor12345`  | `/doctor` |
| Patient | `patient@clinic.test` | `patient12345` | `/patient` |
| Front desk | `desk@clinic.test` | `desk12345`    | `/staff` |

Dr. Rao offers video visits and has a registration number; the demo patient has a health profile (penicillin allergy)
and has opted in to AI summaries. **In production the seed creates only the admin** — demo accounts have public passwords.

### Try the end-to-end flow

1. **Patient** → *Find a doctor* → pick a slot (held for 10 minutes) → describe symptoms (try *"crushing chest pain"* and see the
   emergency banner; or a typo like *"chets pian"*) → confirm. A confirmation email prints to the console.
2. **Front desk** → today's list → record **vitals** (try SpO₂ 86 — the doctor is emailed) → **check in**.
3. **Doctor** → open the visit → **Brief** → *Complete visit*: add an ICD diagnosis, prescribe *Amoxicillin* (the penicillin-allergy
   **safety stop** appears; override needs a reason) or *Dolo 650* (brand resolves to paracetamol) → review the **AI draft** → **Approve**.
4. **Patient** → the approved summary appears with the medicine schedule, a printable prescription, and a *Taken* button on reminders.
5. **Admin** → put the doctor on leave for a booked day → the patient is cancelled, emailed alternative slots; open **Settings** and change
   the hold time live; open **Drugs & codes** to import a CSV; check **Analytics** and the **Audit log**.

More detail per role: [docs/user-guide.md](docs/user-guide.md).

---

## Full topology with Docker Compose

Brings up **Postgres + Redis + web + Celery worker + Celery Beat**. The web
container runs `alembic upgrade head`, seeds demo data, then serves.

```bash
docker compose up --build
```

Then open http://localhost:8000/ . Secrets are read from your shell / a repo-root
`.env` (all optional — the stack boots with safe defaults):

```bash
GEMINI_API_KEY=...        # live AI summaries (else deterministic fallback)
EMAIL_BACKEND=smtp        # real email (else console)
SECRET_KEY=...            # change in production
```

Watch the worker/beat logs to see tasks flowing through Redis (hold expiry every
60s, outbox sweep every 120s, reminders, nightly slot generation).

---


## What the app does beyond the spec

> Design rationale: [ARCHITECTURE.md](ARCHITECTURE.md) (addenda 1–3) · safety detail: [docs/clinical-safety.md](docs/clinical-safety.md).

**Safer AI.** The LLM only *drafts*. Urgency is `max(LLM, red-flag rules)` (negation-aware; typo, Hinglish and Devanagari tolerant), the
medication schedule is built from the doctor's structured prescription (never from model text), invented doses/medicines are rejected, and a
post-visit summary reaches the patient only after the doctor approves it. Symptom text goes to an external AI only for patients who opted in.
30 labelled triage cases + a 28-case robustness set gate CI; `python -m tools.eval_llm` scores a live provider.

**A real clinic workflow.** Appointment timeline · atomic visit completion · check-in / no-show / late-cancellation policy · overlap and
active-booking limits · follow-up tracking with reminders and doctor escalation · waitlist that *holds* a freed slot for the next patient ·
alternative slots in leave-cancellation emails · partial-day absences · teleconsult links · front-desk walk-in booking with a queue token.

**Clinical records.** Prescribing safety net (allergy, class cross-reactivity, interactions, daily maximum, duplicates) on a drug knowledge base
(brand → generic) · ICD-10 diagnoses with search · vitals with plausibility checks, severity flags and immediate critical-value alerts ·
printable prescription (registration number, diagnosis) and invoice (GST optional).

**Patients.** Health profile and family members · structured intake · "which doctor should I see?" · Q&A grounded in their own approved visit ·
summary translated into their language · medicine reminders at *their* daily times with a one-tap "taken" link and adherence · document uploads ·
SMS / WhatsApp reminders · password reset, sign-out-everywhere · data export and account deletion.

**Clinic management.** Live **admin settings** (17 operational rules, audited, no restart) · **drug / interaction / ICD** import (CSV) ·
analytics (no-show rate, utilisation, AI fallback rate, follow-up conversion, revenue, top diagnoses) · audit log · front-desk role ·
optional payments (Razorpay, or a dev mock) with refund policy · `/metrics`.

**Hardened.** Token revocation, account lockout, security headers, upload sniffing, single-use reset links, a startup guard that refuses an
unsafe `ENV=production` configuration, and an RBAC matrix enforced as a test on every endpoint.

### Honest limits
A **starter** drug set (≈140 generics, 42 interaction rules) and ICD list (≈225 codes) ship; load complete licensed data by CSV
([docs/operations.md §4](docs/operations.md#4-reference-data-drugs-interactions-icd-10)). Not built: multi-clinic tenancy, two-way calendar
busy-time sync, e-mail verification, per-patient time zones, between-visit check-in questionnaires, paediatric vitals ranges, e-signature
certificates. The UI was verified by rendering tests and a cookie/CSRF end-to-end harness, **not** in an automated real-browser test; the AI paths
were exercised with fakes and the offline fallback (no API key in CI). Details: [docs/clinical-safety.md §7](docs/clinical-safety.md#7-limits-and-what-to-do-before-real-clinical-use).

---

## Configuration

All settings are environment variables (`pydantic-settings`); copy [`backend/.env.example`](backend/.env.example) to `backend/.env`.
**Nothing is required to start.** All 70 settings, their defaults and whether an admin can change them live are in
**[docs/configuration.md](docs/configuration.md)**. The ones you will touch first:

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./hcv.db` | SQLite dev / Postgres prod (`postgresql://user:pass@host:5432/hcv`) |
| `SECRET_KEY` | dev value | Signs logins — **unique, 32+ chars in production** |
| `ENV` | `development` | `production` turns on the startup safety guard |
| `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` | empty | Live AI summaries; empty → offline fallback |
| `REQUIRE_AI_CONSENT` / `REQUIRE_SUMMARY_APPROVAL` | `true` / `true` | Patient opt-in for AI · doctor approval of AI drafts |
| `EMAIL_BACKEND` | `console` | `console` \| `smtp` \| `sendgrid` (+ `SMS_BACKEND=twilio`) |
| `REDIS_URL`, `CELERY_TASK_ALWAYS_EAGER` | local, `true` | Optional infrastructure; `false` + worker for the real topology |
| `PAYMENTS_ENABLED`, `PAYMENT_PROVIDER` | `false`, `mock` | Online payment (use `razorpay` in production) |

Operational rules (hold time, cancellation cut-off, clinic name, GST…) can be changed **live** by an admin at `/admin/settings` — no restart.

---

## AI summaries — prompts and safety

The two task sentences required by the spec are used **verbatim** (`PREVISIT_PROMPT_TEMPLATE`, `POSTVISIT_PROMPT_TEMPLATE` in
[`prompts.py`](backend/app/services/llm/prompts.py)) and each summary persists `provider`, `model`, `prompt`, `raw_output`, `latency_ms`,
`status` and its approval state in `summaries`. Around them the system adds what a safe deployment needs: a system prompt, patient text inside
delimited data blocks, structured JSON output for both calls, and the checks below.

```
Analyse these symptoms and return: urgency level (Low / Medium / High), chief complaint, and three suggested questions for the doctor. Symptoms: {symptoms}
Convert these clinical notes into a patient-friendly summary with medication schedule and follow-up steps: {notes}
```

| Stage | Control |
|---|---|
| Input | Sanitised; emails/phones redacted; AI used only with patient consent |
| Pre-visit | `urgency = max(AI, rules)`; rules are negation-, typo-, Hinglish-aware; High shows an emergency banner |
| Post-visit | AI is **not** asked for medicines — the schedule comes from the prescription; draft validated for invented doses/medicines/diagnoses |
| Release | Draft is `pending` until the **doctor approves** (editable); overdue drafts are nudged |
| Failure | Timeout that really cancels, circuit breaker, deterministic fallback (`status='fallback'`) — booking and visits never break |

Full detail and limits: [docs/clinical-safety.md](docs/clinical-safety.md).

---

## Google Calendar setup (optional)

1. In [Google Cloud Console](https://console.cloud.google.com/) create OAuth 2.0
   credentials (Web application).
2. Add the redirect URI: `http://localhost:8000/api/integrations/google/callback`
   (must match `GOOGLE_REDIRECT_URI`).
3. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`.
4. In the app, connect via `GET /api/integrations/google/authorize`. Refresh
   tokens are **Fernet-encrypted at rest**. Calendar events are created on
   confirm, updated on reschedule, and deleted on cancel. Unconfigured → logged
   no-op (no errors).

---

## API overview

**101 endpoints**, documented interactively at `/docs` and as a table in **[docs/api-reference.md](docs/api-reference.md)** — generated from the
running app, including *which roles can call each endpoint* (measured, and enforced by a test). Conventions: `Authorization: Bearer <jwt>` or the
session cookie + `X-CSRF-Token`; `Idempotency-Key` on booking writes; errors are `{"detail": "..."}` with `401/402/403/404/409/422`.

Groups: auth · doctors & slots · patient appointments · doctor visits · profile & family · workflow (follow-ups, waitlist, front desk, reminders) ·
AI helpers · clinical reference & vitals · payments · documents · admin (doctors, leave, absences, staff, analytics, audit, settings, reference data) ·
printables & metrics · Google Calendar · health (`/healthz` liveness, `/readyz` readiness: DB required, Redis degraded-only).

---

## Background jobs (Celery Beat)

| Job | Task | Cadence |
|---|---|---|
| Release expired holds (then offer to waitlist) | `holds.expire` | 60 s |
| Re-drive queued email / SMS / WhatsApp | `email.sweep` | 120 s |
| Due medicine reminders | `reminders.medications` | 60 s |
| Upcoming-appointment reminders (24 h) | `reminders.appointments` | 300 s |
| Extend medicine reminders for long courses | `reminders.extend` | daily 03:00 UTC |
| Follow-up reminders + doctor escalation | `followups.dispatch` | hourly :05 |
| Nudge doctors about unapproved AI drafts | `summaries.nudge` | hourly :20 |
| Roll the slot window forward | `slots.generate` | daily 02:15 UTC |

```bash
celery -A app.celery_app:celery_app worker --loglevel=info
celery -A app.celery_app:celery_app beat   --loglevel=info     # exactly one beat
```

With `CELERY_TASK_ALWAYS_EAGER=true` (default) they run inline — no worker needed. Details: [docs/operations.md §6](docs/operations.md#6-background-jobs).

---

## Database schema

**27 tables** in one portable schema — full guide with an ER diagram, constraints and data lifecycle in **[docs/data-model.md](docs/data-model.md)**.
The heart of it: **`slots`** (inventory — the compare-and-swap unit; unique `(doctor_id, start_time)`) versus **`appointments`** (clinical record;
unique `slot_id`), so racing happens only on slots. Around them: profiles and family, event log, summaries (every AI output), prescriptions and
reminders, diagnoses, vitals, payments, documents, the message outbox (unique `dedupe_key`), audit log, runtime settings, and the drug / interaction /
ICD reference tables.

**Migrations:** Alembic drives both engines from `DATABASE_URL` (`render_as_batch` on SQLite); four revisions, each tested on a populated database.
On SQLite the app also creates tables at startup; Postgres needs `alembic upgrade head`. Reference data (drugs, interactions, ICD) is seeded on first start.

---

## Testing

```bash
cd backend
pytest                                     # 186 tests, ~1 minute, no external services
PYTHONPATH=. python tools/e2e_journey.py   # 68 checks through the real cookie + CSRF path
```

Highlights: threaded double-hold race (exactly one `201`, one `409`) · **an RBAC matrix over every endpoint** (anonymous always refused; 32 endpoints
with exact per-role expectations) · triage evaluation sets (zero under-triage allowed) · atomic visit completion · prescribing safety, drug resolution,
ICD and vitals · admin settings (bounds, all-or-nothing, secrets rejected) · migrations · and **the docs themselves** (generated references must be
current, every setting documented, every link alive). What is *not* covered (real browser, live AI/SMS/payment providers, load) is listed in
**[docs/testing.md](docs/testing.md)**.

---

## Project structure

```
.
├── backend/
│   ├── app/
│   │   ├── main.py            # app factory, request IDs, security headers, startup guard, routers
│   │   ├── config.py          # 70 settings (+ production safety guard)
│   │   ├── models.py          # 27 SQLAlchemy tables
│   │   ├── security.py        # bcrypt, JWT (revocable), cookie/bearer, RBAC, CSRF
│   │   ├── routers/           # auth, doctors, appointments, visits, workflow, profile, ai, clinical,
│   │   │                      #   payments, documents, printables, admin(+ops, settings), integrations, quick, pages
│   │   ├── services/          # booking (CAS state machine), llm/ (provider, safety, assistant), prescribing, drugdb,
│   │   │                      #   vitals, coding, waitlist, followups, walkin, payments, data_rights, runtime_settings,
│   │   │                      #   reminders, notifications, email, calendar, events (timeline + audit) ...
│   │   ├── data/              # curated starter drugs, interaction rules, ICD-10
│   │   ├── infra/             # redis, cache, locks, idempotency, rate limit (all degrade safely)
│   │   ├── tasks/             # Celery tasks (email, calendar, reminders, holds, follow-ups, nudges)
│   │   ├── templates/ static/ # Jinja pages; app.js + features.js
│   │   ├── seed.py refdata.py # demo seed · drug/ICD loader CLI
│   ├── alembic/               # 4 migrations
│   ├── tests/                 # 186 tests (+ eval/ triage cases)
│   ├── tools/                 # e2e_journey, eval_llm, gen_api_docs, gen_config_docs
│   └── requirements.txt · .env.example · Dockerfile · fly.toml
├── docs/                      # how-it-works, user-guide, clinical-safety, operations, configuration*, api-reference*, data-model, testing
├── docker-compose.yml         # web + worker + beat + redis + postgres
└── README.md · DESIGN.md · ARCHITECTURE.md        (* generated)
```

---

## 🚀 Why This Project Stands Out (For Recruiters)

I'm **Parth Jain** — CS undergrad @ VIT Bhopal. I built this project to demonstrate that I don't just write "happy path" code; I build systems that behave correctly under race conditions, partial failures, and real-world edge cases. 

This isn't a simple CRUD demo. Every layer is intentional. My goal was to prove I can **design before I code** (translating a 186-line plan into a 400+-line `ARCHITECTURE.md` and a 1,000+-line `docs/` set), **prove correctness logically**, and **ship a resilient system** that runs degraded on `sqlite:///` locally, yet scales effortlessly to `Postgres+Redis+Celery` in production.

### 🧠 Core CS Skills & Architecture Demonstrated
- **Distributed Concurrency & ACID:** Implemented a lock-free Compare-And-Swap (CAS) state machine in `services/booking.py`. This ensures zero double-bookings without relying on DB-specific `SELECT FOR UPDATE` locks.
- **System Resilience (Graceful Degradation):** Designed the architecture so that the core booking flow never breaks. If Redis goes down, caching and rate-limiting fail open. If the LLM times out, a deterministic fallback heuristic kicks in. If the email API fails, an at-least-once Celery outbox pattern queues the message for retry.
- **Advanced State Management:** Separated the domain model into `slots` (inventory/concurrency) and `appointments` (clinical record), ensuring that racing happens only on slots, keeping clinical writes contention-free.
- **Security & Authorization:** Engineered dual-mode authentication (Cookie for UI, Bearer JWT for API). Implemented robust CSRF double-submit tokens and Fernet encryption at-rest for Google OAuth refresh tokens.

### 💡 Key Problem Solving & Decisions
| The Challenge | My Approach | The "Why" |
|---|---|---|
| **Preventing Double Bookings** | Single atomic `UPDATE ... WHERE status` CAS. | It is DB-agnostic (works on both SQLite and Postgres), avoids long transactions, and `rowcount` acts as an absolute proof of victory. |
| **Slot Availability Calculation** | Materialized pre-generated rows instead of dynamic gap calculation. | Gives a natural row-level lock target, enables `ON CONFLICT DO NOTHING` idempotency, and maintains a clean audit trail. |
| **Abandonment during Form-Fill** | A 2-phase hold (`free → held` for 10m). | Safely reserves the slot while patients read the AI summary, with a background Celery Beat sweep to reclaim abandoned holds. |
| **Notification Failures** | Persist-then-send outbox table + 120s Beat sweep. | Guarantees durable, exactly-once delivery (via `dedupe_key`), surviving transient SMTP/Provider outages. |
| **Doctor Leave Conflicts** | Atomic cascade: cancels appointments, enqueues emails, deletes calendar events. | Ensures no data anomalies exist when a doctor takes sudden leave. Bumped cache versions provide O(1) cache invalidation. |

---

## 🔍 How to Test Like an Engineer (Live App Walkthrough)

I want you to try breaking the app at **[https://hcv-parth.up.railway.app](https://hcv-parth.up.railway.app)**. Here is exactly what to notice:

### 1. Upfront Polish & Performance (30s)
* **The Design:** Check out the warm mid-greige, terracotta, and forest UI (`style.css`). It's intentionally designed not to look like another generic "dark mode AI" wrapper.
* **Frictionless Login:** Go to `/login` and tap the demo buttons to instantly fill credentials (`patient@clinic.test`, `dr.rao@clinic.test`, `admin@clinic.test`).
* **Performance:** Notice the speed. `GET /api/doctors` is cached and versioned. Assets are properly cache-busted via mtime.

### 2. The Patient Flow (Concurrency in Action)
* **Start a Hold:** Log in as Patient. Search doctors and pick a slot. Notice the `Idempotency-Key` being sent under the hood (preventing double-creation on network retries).
* **The Countdown:** Watch the live `Hold: MM:SS` countdown timer. It turns red under 1 minute.
* **AI Degradation Test:** Submit symptoms. The app uses a Gemini LLM, but if you look at the backend code, you'll see a deterministic offline fallback heuristic (`_HIGH`/`_MEDIUM`) ready to take over if the AI fails.
* **The Guarantee:** Open a second incognito tab. Try to book the exact same slot. You will immediately hit a `409` conflict — this is the CAS barrier protecting the DB.
* **Rescheduling:** Try to reschedule. The app fetches available slots and only frees your old slot *if* the new CAS hold succeeds.

### 3. Subtle Engineering Details
* **Idempotent Holds:** If you click "Hold" twice on the same slot as the same patient without an idempotency key, it doesn't throw a 409. It returns your *existing* holding appointment. This handles edge cases where Redis is down and rate-limits fail open!
* **UX Nuances:** The Patient appointments page is deliberately collapsed to avoid clutter. Prescriptions intelligently show "pending (+2 more)" previews.
* **Security Checks:** Inspect network requests. Every mutating `POST` echoes an `X-CSRF-Token` header. Rate limiting (`30/300s`) protects the endpoints.

### 4. Doctor & Admin Workflows
* **Doctor Experience:** Log in as a Doctor. Notice how the schedule is auto-sorted, and the AI pre-visit urgency badges help prioritize. Complete a visit with shorthand notes (e.g., `1-0-1`, `PRN`), and see it automatically generate a patient-friendly summary and medication reminders (capped at 30 days via a unique constraint).
* **Admin Experience:** Log in as Admin. Put a doctor on leave. Notice the system's atomicity: it adds `blocked` slots, queues per-patient cancellation emails, and handles calendar deletes. Removing the leave flips the slots back to `free` without erroneously restoring cancelled appointments.

**Deployment Proof:** The app runs with full CI/CD on Railway, mapping `fly.toml` to a `Postgres + Redis + Celery + FastAPI` topology. It boots with `alembic upgrade head` and idempotent data seeding. Legal pages exist (`/privacy#tos`) for OAuth domain consent screens.

## Deployment notes

Full guide: **[docs/operations.md](docs/operations.md)**. In short:

- **Web:** `alembic upgrade head`, then `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers N --proxy-headers` behind TLS
  (uvicorn 0.52 removed `uvicorn.workers`, so run uvicorn directly rather than gunicorn + `UvicornWorker`).
- **Worker + Beat:** one or more `celery worker`; **exactly one** `celery beat`.
- **`ENV=production` is guarded:** the app refuses to start without a unique 32+-char `SECRET_KEY`, `DEBUG=false`, `COOKIE_SECURE=true`,
  a non-demo admin password and Postgres (and, with payments on, a real provider). `fly.toml` sets `ENV=production`, so set these secrets first.
- **Production seeding creates only the admin**; demo accounts are skipped. Set `FERNET_KEY` explicitly before ever rotating `SECRET_KEY`.
- Use a **persistent volume** for `UPLOAD_DIR`; back it up with the database.
- Secrets are never committed — everything comes from the environment.
