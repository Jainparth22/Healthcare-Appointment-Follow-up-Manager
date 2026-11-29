# Healthcare Appointment & Follow-up Manager

A clinic platform with **patient / doctor / admin** portals. Patients book
appointments, submit symptoms (→ AI pre-visit summary with urgency), and receive
a patient-friendly post-visit summary plus medication reminders. Doctors manage
their schedule and record visit notes + prescriptions. Admins manage doctor
profiles, working hours, and leave. The system prevents double-booking, handles
simultaneous bookings safely, notifies patients when a doctor goes on leave, and
degrades gracefully when the LLM, email, calendar, or Redis are unavailable.

- **Backend:** FastAPI + Uvicorn (JSON API + Jinja2 pages with plain JavaScript)
- **Data:** SQLAlchemy 2.0 + Alembic, single `DATABASE_URL` switch (SQLite dev/tests · Postgres prod)
- **Async:** Redis + Celery (worker + Beat) for email, calendar, reminders, hold-expiry, slot generation
- **AI:** Google Gemini behind a pluggable provider interface, always with a deterministic fallback

> **Design docs:** [DESIGN.md](DESIGN.md) (≤800-word write-up of the four hard
> problems) · [ARCHITECTURE.md](ARCHITECTURE.md) (full deep-dive: diagrams,
> concurrency proof, failure modes, scaling, security, trade-offs).

---

## Quickstart — zero external infrastructure

No Redis, no Postgres, no API keys required. Uses SQLite, runs Celery tasks
inline, prints email to the console, and uses the LLM fallback.

```bash
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
alembic upgrade head        # or skip — SQLite auto-creates tables on startup
python -m app.seed          # demo admin + doctor + patient, and a bookable slot window
uvicorn app.main:app --reload
```

Open:

- **App:** http://localhost:8000/ (login / register)
- **API docs (Swagger):** http://localhost:8000/docs
- **Readiness:** http://localhost:8000/readyz

### Demo accounts (from `python -m app.seed`)

| Role    | Email                | Password      |
|---------|----------------------|---------------|
| Admin   | `admin@clinic.test`  | `admin12345`  |
| Doctor  | `dr.rao@clinic.test` | `doctor12345` |
| Patient | `patient@clinic.test`| `patient12345`|

### Try the end-to-end flow

1. Log in as the **patient** → search doctors → pick a slot → **hold** →
   enter symptoms (see the AI pre-visit summary + urgency) → **confirm**.
   A booking-confirmation email prints to the console; an outbox row is created.
2. Log in as the **doctor** → open the visit → add notes + a prescription →
   **complete** (generates the patient-friendly post-visit summary and schedules
   medication reminders).
3. Log in as the **admin** → mark the doctor on **leave** for the booked day →
   the affected patient's appointment is cancelled and a cancellation email is
   enqueued.

---

## Full topology with Docker Compose

Brings up **Postgres + Redis + web + Celery worker + Celery Beat**. The web
container runs `alembic upgrade head`, seeds demo data, then serves.

```bash
export SECRET_KEY=$(python -c "import secrets;print(secrets.token_urlsafe(48))")
# Windows PowerShell: $env:SECRET_KEY = python -c "import secrets;print(secrets.token_urlsafe(48))"
docker compose up --build
```

Then open http://localhost:8000/ . Secrets are read from your shell / a repo-root
`.env` (`SECRET_KEY` is required, the rest are optional):

```bash
GEMINI_API_KEY=...        # live AI summaries (else deterministic fallback)
EMAIL_BACKEND=smtp        # real email (else console)
SECRET_KEY=...            # required, 32+ random characters
```

Watch the worker/beat logs to see tasks flowing through Redis (hold expiry every
60s, outbox sweep every 120s, reminders, nightly slot generation).

---

## Configuration

All settings are environment-driven (`pydantic-settings`). Copy
[`backend/.env.example`](backend/.env.example) to `backend/.env` and adjust.
Every value has a safe default — **nothing is required to start.**

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./hcv.db` | DB switch. Postgres: `postgresql+psycopg://user:pass@host:5432/hcv` |
| `SECRET_KEY` | dev value | Signing and encryption keys. **Required (32+ chars) in production or with a server database** |
| `BASE_URL` | `http://localhost:8000` | Used for OAuth redirects / links |
| `CLINIC_TZ` | `Asia/Kolkata` | Timezone working hours are expressed in (storage is UTC) |
| `REDIS_URL` | `redis://localhost:6379/0` | Cache, locks, idempotency, rate limit, Celery broker |
| `CELERY_TASK_ALWAYS_EAGER` | `true` | `true` = run tasks inline (no worker). `false` for real topology |
| `HOLD_MINUTES` | `10` | How long a slot stays reserved during form-fill |
| `SLOT_WINDOW_DAYS` | `60` | Rolling horizon of pre-generated slots |
| `LLM_PROVIDER` | `gemini` | `gemini` \| `anthropic` |
| `GEMINI_API_KEY` | *(empty)* | [Free key](https://aistudio.google.com/app/apikey). Empty → deterministic fallback |
| `GEMINI_MODEL` | `gemini-3.6-flash` | Gemini model |
| `EMAIL_BACKEND` | `console` | `console` \| `smtp` \| `sendgrid` |
| `EMAIL_MAX_ATTEMPTS` | `5` | Outbox retries before a message is marked `dead` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | *(empty)* | Google Calendar OAuth (unset → logged no-op) |
| `FERNET_KEY` | *(derived)* | Encrypts OAuth refresh tokens at rest; derived from `SECRET_KEY` if unset |
| `RATE_LIMIT_ENABLED` | `true` | Redis token-bucket limiter on login/register/booking |
| `SEED_ADMIN_EMAIL` / `SEED_ADMIN_PASSWORD` | `admin@clinic.test` / `admin12345` | Seed admin |
| `SEED_DEMO` | `false` | In production, also create the demo doctor and patient |
| `MAX_ACTIVE_HOLDS` | `3` | Unconfirmed slots one patient may hold |

---

## AI summaries — prompts 

The prompts are used as written below, and each summary persists its
`provider`, `model`, `prompt`, `raw_output`, `latency_ms`, and `status` in the
`summaries` table for auditability ([`app/services/llm/prompts.py`](backend/app/services/llm/prompts.py)).

**Pre-visit** (structured output: `urgency_level ∈ {Low, Medium, High}`,
`chief_complaint`, three `suggested_questions`):

```
Analyse these symptoms and return: urgency level (Low / Medium / High), chief complaint, and three suggested questions for the doctor. Symptoms: {symptoms}
```

**Post-visit** (patient-friendly summary + medication schedule + follow-up):

```
Convert these clinical notes into a patient-friendly summary with medication schedule and follow-up steps: {notes}
```

**Graceful failure:** every provider call is wrapped with a timeout + try/except.
On a missing key, API error, timeout, or schema-validation failure, the pre-visit
path falls back to a deterministic keyword urgency heuristic and the post-visit
path to a templated summary, stored with `status='fallback'`. The booking and
visit flows never break.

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

Interactive docs at `/docs`. All `/api/*` endpoints accept `Authorization:
Bearer <jwt>`; browser pages use an httpOnly cookie + CSRF token. Bearer requests
are CSRF-exempt.

**Auth** (`/api/auth`)
- `POST /register` · `POST /login` · `POST /logout` · `GET /me`

**Doctors** (`/api/doctors`, any authenticated user)
- `GET /` (search by `?specialisation=`) · `GET /{id}` · `GET /{id}/slots?date=` (cached)

**Appointments** (`/api/appointments`, patient)
- `POST /hold` · `POST /{id}/symptoms` · `POST /{id}/confirm` ·
  `POST /{id}/cancel` · `POST /{id}/reschedule` · `GET /mine`
- `hold`/`confirm` accept an `Idempotency-Key` header (replayed on retry)

**Visits** (`/api/visits`, doctor)
- `GET /schedule` · `GET /appointments/{id}/previsit` · `POST /appointments/{id}/complete`

**Admin** (`/api/admin`, admin only — router-level RBAC)
- `POST /doctors` · `GET /doctors` · `GET /doctors/{id}` · `PATCH /doctors/{id}`
- `PUT /doctors/{id}/working-hours` · `POST /doctors/{id}/leave` ·
  `DELETE /doctors/{id}/leave/{leave_date}`
- `GET /outbox?status=&limit=` (dead-letter / delivery view)

**Integrations** (`/api/integrations/google`)
- `GET /status` · `GET /authorize` · `GET /callback` · `POST /disconnect`

**Health** — `GET /healthz` (liveness) · `GET /readyz` (readiness: DB required,
Redis degraded-only; 503 only if the DB is unreachable)

---

## Background jobs (Celery Beat)

| Job | Task | Cadence |
|---|---|---|
| Expire abandoned holds → return slot to `free` | `holds.expire` | 60s |
| Re-drive pending/failed email outbox | `email.sweep` | 120s |
| Schedule further doses of long prescriptions | `reminders.extend` | daily 01:30 UTC |
| Dispatch due medication reminders | `reminders.medications` | 60s |
| Dispatch upcoming-appointment reminders (24h window) | `reminders.appointments` | 300s |
| Roll the slot window forward for all active doctors | `slots.generate` | nightly 02:15 UTC |

Run them in production with:

```bash
celery -A app.celery_app:celery_app worker --loglevel=info
celery -A app.celery_app:celery_app beat --loglevel=info
```

---

## Database schema (11 tables)

`users`, `doctor_profiles`, `doctor_working_hours`, `doctor_leaves`,
**`slots`** (inventory/concurrency — the CAS unit; unique `(doctor_id,
start_time)`), **`appointments`** (clinical record; unique `slot_id`),
`summaries` (stored LLM outputs), `prescriptions`, `medication_reminders`
(unique `(prescription_id, scheduled_at)`), `email_outbox` (unique `dedupe_key`),
`google_credentials` (Fernet-encrypted refresh token). See
[ARCHITECTURE.md](ARCHITECTURE.md) §3 for the ER diagram and the inventory-vs-record
rationale.

**Migrations:** Alembic drives both engines from `DATABASE_URL`
(`render_as_batch` on SQLite). On SQLite the app also auto-creates tables at
startup, so `alembic upgrade head` is optional for local dev but required for
Postgres.

---

## Testing

```bash
cd backend
pytest
```

The suite runs entirely on SQLite (temp file, zero infra) and covers: sequential + **threaded** double-hold races (exactly one 201, one
409), idempotency-key replay, availability excluding non-free slots, doctor-leave
cascade + cancellation email, LLM pre-visit fallback (valid `Low/Medium/High`
with no key), RBAC (patient → 403 on admin routes), and the email-outbox
dead-letter path.

---

## Project structure

```
HCV/
├── backend/
│   ├── app/
│   │   ├── main.py            # app factory, logging, request IDs, error handler, routers
│   │   ├── config.py          # pydantic-settings (single DATABASE_URL switch)
│   │   ├── database.py        # engine/SessionLocal/Base + portable UTCDateTime
│   │   ├── models.py          # SQLAlchemy 2.0 models
│   │   ├── security.py        # bcrypt, JWT, cookie/bearer, RBAC, CSRF
│   │   ├── celery_app.py      # Celery instance + Beat schedule
│   │   ├── seed.py            # idempotent demo seeding
│   │   ├── infra/             # redis, cache, locks, idempotency, ratelimit (all degrade)
│   │   ├── routers/           # auth, doctors, appointments, visits, admin, integrations, health, pages
│   │   ├── services/          # booking, llm/, email, calendar, reminders, accounts
│   │   ├── tasks/             # celery: email, calendar, reminders, holds
│   │   ├── templates/         # Jinja2 (login, patient, doctor, admin, book)
│   │   └── static/            # css / javascript
│   ├── alembic/ + alembic.ini # migrations
│   ├── tests/                 # pytest (concurrency, idempotency, leave, llm, rbac, outbox, availability)
│   ├── requirements.txt
│   ├── .env.example
│   └── Dockerfile
├── docker-compose.yml         # web + worker + beat + redis + postgres
├── README.md · DESIGN.md · ARCHITECTURE.md
```

---

## What to look at

| Problem | Approach | Where |
|---|---|---|
| Two people booking one slot | One conditional `UPDATE`; the row count decides | `services/booking.py` |
| Stale cancel or reschedule | Compare-and-set on the appointment too; a slot is released only by the appointment holding it | `services/booking.py` |
| Finishing a visit twice | The visit is claimed and prescriptions saved in one transaction | `routers/visits.py` |
| Medicine schedules | Only fully recognised wording creates reminders | `services/reminders.py` |
| Email retries | Outbox row claimed before sending | `services/email.py` |
| Slow or missing AI | Stop waiting after the timeout, use a fallback | `services/llm/` |
| Calendar connect | State signed with its own key and tied to the browser | `routers/integrations.py` |

Each of these has a test in [`backend/tests`](backend/tests).

## Limits

- Email is at-least-once: a crash at the wrong moment can resend, and a crash just after a booking can lose its message.
- Rate limits, caching and idempotency replay need Redis and switch off without it.
- The limit of 3 unconfirmed holds is not exact under simultaneous requests.
- Fallback urgency is keyword matching. It ignores negation ("no chest pain" scores High).
- Without an AI key the visit summary is the doctor's notes as written.
- Reminders use fixed clinic times. Wording such as "twice a week" or "monthly" creates none, and the doctor is told.
- Tests run on SQLite without Redis. Not for real patient data.

## Corrections to earlier versions

Earlier versions had these faults, now fixed: a calendar-connect value could be used as a login; a deployment could start with the public default secret; simultaneous requests could duplicate prescriptions, send an email twice or free another patient's slot; weekly medicines were reminded daily; and the AI timeout did not stop the wait.

## Deployment notes

- **Required:** `ENV=production`, a random `SECRET_KEY` of 32+ characters, `COOKIE_SECURE=true`, and your own `SEED_ADMIN_PASSWORD`. The app refuses to start with a weak key.
- Demo doctor and patient accounts are not created in production unless `SEED_DEMO=true`. Their passwords are public.
- **Web:** `alembic upgrade head`, then `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers` behind TLS.
- **Worker and Beat:** `celery worker` processes and exactly one `celery beat`, with `CELERY_TASK_ALWAYS_EAGER=false`.
- `docker-compose.yml` shows the service layout.
