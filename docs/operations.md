# Operations guide

Running, deploying, upgrading, monitoring and troubleshooting the system. Settings are listed in [configuration.md](configuration.md); architecture rationale is in [ARCHITECTURE.md](../ARCHITECTURE.md).

## 1. Ways to run it

| Mode | Command | Needs | Use for |
|---|---|---|---|
| **Zero-infrastructure** | `cd backend && pip install -r requirements.txt && python -m app.seed && uvicorn app.main:app --reload` | Python 3.12+ | Development, demos, the whole test-suite. SQLite, tasks run inline, email prints to the console, offline AI fallback |
| **Full topology** | `docker compose up --build` | Docker | Postgres + Redis + web + Celery worker + Celery beat on a laptop |
| **Production** | Web + worker + **exactly one** beat, managed Postgres and Redis | See §2 | Real clinic |

Open `http://localhost:8000/`, Swagger at `/docs`, readiness at `/readyz`.

## 2. Production checklist

The app **refuses to start** when `ENV=production` and any of these are wrong (it prints which):

| Requirement | Setting |
|---|---|
| Unique random secret, 32+ chars | `SECRET_KEY` |
| Debug off | `DEBUG=false` |
| HTTPS-only cookies | `COOKIE_SECURE=true` |
| Not the demo admin password | `SEED_ADMIN_PASSWORD` |
| A real database | `DATABASE_URL=postgresql://…` (not SQLite) |
| No mock payment provider while payments are on | `PAYMENT_PROVIDER=razorpay` |

Also do these (not enforced by the guard):

- **Terminate TLS** in front (`uvicorn … --proxy-headers`); set `BASE_URL` to the public https address (it appears in emails and one-tap links).
- `CELERY_TASK_ALWAYS_EAGER=false`, a worker, and **one** beat process (two beats would double-schedule jobs).
- Set `FERNET_KEY` **explicitly before** rotating `SECRET_KEY`: if unset it is *derived* from `SECRET_KEY`, so rotating the secret would make stored Google Calendar tokens unreadable.
- A real `EMAIL_BACKEND` (`smtp` or `sendgrid`) and, if used, Twilio and Razorpay credentials.
- A **persistent volume** for `UPLOAD_DIR` (patient documents are files on disk, not in the database).
- Set `METRICS_TOKEN` if you want `/metrics`.
- Give every doctor a **registration number** (admin → edit doctor): prescriptions print a warning without one.
- `fly.toml` already sets `ENV=production`, so set the secrets above on the platform before the first deploy.

> **Demo accounts:** `python -m app.seed` (run by the Dockerfile and `fly.toml` on every start) creates only the **admin** when `ENV=production`. The demo doctor, patient and front-desk accounts, whose passwords are public, are created only outside production.

### Commands

```bash
# web (migrates, then serves)
alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2 --proxy-headers
# background work
celery -A app.celery_app:celery_app worker --loglevel=info --concurrency=4
celery -A app.celery_app:celery_app beat   --loglevel=info        # exactly one of these
```

## 3. Upgrading an existing installation

1. **Back up** the database (and `UPLOAD_DIR`).
2. Deploy the new code, then `alembic upgrade head`. Four revisions exist ([data-model §6](data-model.md#6-migrations)); each was tested on a populated database, including a downgrade/upgrade round trip.
3. Restart web and worker. On first start the app **seeds the starter reference data** (drugs, interaction rules, ICD codes) if those tables are empty; it never overwrites later edits.
4. Expect these behaviour changes for *existing* data:
   - **AI consent:** existing patients start with `ai_consent = false`, so their text is **not** sent to the external AI until they opt in on their profile (they are also asked while booking). This is deliberate. To change the clinic-wide rule use *Settings → Require patient consent for AI*.
   - **Doctor approval:** AI post-visit summaries now stay *pending* until the doctor approves them. Doctors should open **Summaries awaiting your approval** daily (a nudge email goes out after 4 hours).
   - **Registration numbers:** add them for every doctor.
5. Rollback: `alembic downgrade -1` reverses a revision (data in dropped columns/tables is lost — restore from the backup if needed).

## 4. Reference data (drugs, interactions, ICD-10)

The system ships a **starter set** (≈140 drugs, 42 interaction rules, ≈225 ICD-10 codes). It is not a complete formulary. To extend it:

```bash
cd backend
python -m app.refdata summary
python -m app.refdata import-drugs my-drugs.csv
python -m app.refdata import-icd   my-icd10.csv
```

(or the admin page **Drugs & codes**, which uploads the same CSVs).

| File | Columns (header row required) |
|---|---|
| Drugs | `generic_name, classes, brands, atc_code, max_daily_mg, forms, notes` — use `\|` between several classes/brands; `forms` like `tablet:500 mg\|650 mg;syrup:125 mg/5 ml`; a `+` in the name marks a fixed-dose combination (no daily ceiling is checked for it) |
| ICD-10 | `code, title, chapter` — `E119` and `E11.9` are both accepted |

- Imports **update existing rows** (matched by normalised name / code) and add new ones; bad rows are skipped and counted.
- Class labels matter: allergy and interaction rules work on classes (`penicillin`, `nsaid`, `ssri`, `ace-inhibitor`, `statin`, …). Reuse the labels already in the starter set so your rules and the checker agree.
- **Sources** (check each licence): India — CDSCO approved-drug lists, the National List of Essential Medicines; global — WHO ATC/DDD index, RxNorm (NLM), openFDA labels; ICD-10 — WHO ICD-10 (licensed), ICD-10-CM (US, public domain) or the ICD-11 API.
- **Have a pharmacist review** interaction rules you depend on before relying on them clinically.

## 5. Changing behaviour without a deploy

Admin → **Settings** (`/admin/settings`) edits 17 operational settings live (booking rules, clinic details, GST, AI approval/consent, payments switch, retry count). Mechanics worth knowing:

- Stored in `app_settings`; each process re-reads them at most every **20 seconds** (web: on request; workers: before each task). No restart.
- Saves are all-or-nothing and **audited** (`HOLD_MINUTES: 10 -> 15`). **Reset** deletes the override and restores the environment default.
- Anything not in the whitelist (secrets, URLs, cookie flags, `ENV`) is rejected by the API as well as hidden in the UI.
- `PAYMENTS_ENABLED=true` is refused with the mock provider in production.

## 6. Background jobs

| Beat name | Task | Schedule | Notes |
|---|---|---|---|
| expire-stale-holds | `holds.expire` | 60 s | Frees abandoned holds, then offers the slot to the waitlist |
| sweep-email-outbox | `email.sweep` | 120 s | Re-sends pending/failed messages (email, SMS, WhatsApp) |
| dispatch-medication-reminders | `reminders.medications` | 60 s | Due doses; message carries the one-tap "taken" link |
| dispatch-appointment-reminders | `reminders.appointments` | 300 s | 24-hour heads-up (+ SMS/WhatsApp copy if chosen) |
| extend-medication-reminders | `reminders.extend` | daily 03:00 UTC | Next 30-day window for long courses |
| dispatch-followups | `followups.dispatch` | hourly :05 | One reminder stage per run: due−2 d, due, +3 d, +7 d; then tells the doctor once |
| nudge-pending-approvals | `summaries.nudge` | hourly :20 | One email per doctor per day for drafts older than `SUMMARY_NUDGE_HOURS` |
| generate-slot-window | `slots.generate` | daily 02:15 UTC | Keeps the booking window rolling |

Plus on-demand tasks: `email.send`, `calendar.create/update/delete`. Tasks are acks-late and idempotent (dedupe keys, unique constraints), so a crash or a duplicate delivery cannot double-send.

## 7. Monitoring

| Signal | Where | Alert when |
|---|---|---|
| Liveness / readiness | `/healthz`, `/readyz` (503 only if the database is down; Redis is degraded-only) | Probe fails |
| Metrics (Prometheus text) | `/metrics` with `Authorization: Bearer $METRICS_TOKEN` | See below |
| Logs | JSON, one line per request with `X-Request-ID` (echoed in responses) | Error rate, slow requests |
| Admin dashboard | `/admin` — outbox, analytics | Dead letters, high AI fallback rate |

Metrics exposed: `hcv_appointments{status}`, `hcv_outbox{status}`, `hcv_followups{status}`, `hcv_ai_summaries{status}`, `hcv_ai_pending_approval`, `hcv_llm_circuit_open`.

Suggested alerts: `hcv_outbox{status="dead"} > 0` · `hcv_llm_circuit_open == 1` for more than 10 minutes · `hcv_ai_pending_approval` growing for a day · `/readyz` failing.

## 8. Runbooks

| Symptom | Likely cause | Do this |
|---|---|---|
| Patients say "summary never arrived" | Doctor has not approved the draft | *Doctor → Summaries awaiting approval*; check `hcv_ai_pending_approval`; the nudge email may be going to spam |
| AI summaries all say "offline fallback" | No API key, patient has not consented, provider down, or circuit open | Check `GEMINI_API_KEY`/`ANTHROPIC_API_KEY`, the model name, `hcv_llm_circuit_open`; the breaker retries after `LLM_BREAKER_COOLDOWN_SECONDS`. Patients without consent *always* use the offline path |
| Messages stuck / dead | Provider credentials, DLT/WhatsApp template rules, network | Admin → outbox (error text per row); fix the cause; pending/failed rows retry automatically up to `EMAIL_MAX_ATTEMPTS` |
| Slots stuck "held" | Beat not running | Start exactly one beat; `holds.expire` clears them within a minute |
| Two reminders / duplicate jobs | Two beat processes | Run one beat |
| Patient locked out | 5 wrong passwords → 15-minute lock | Wait, or have them use *Forgot password* (resets the lock) |
| Refund did not happen | Provider refund call failed | The payment stays `paid` (never marked refunded blindly); retry from the provider dashboard, then fix the row |
| Prescription says "registration number not on file" | Doctor profile incomplete | Admin → edit doctor |
| Wrong/unsafe setting saved | Human error | `/admin/settings` → reset; the audit log shows who changed what |
| App will not start in production | Guard tripped | The error lists exactly which setting (§2) |
| Google Calendar tokens stopped working after changing `SECRET_KEY` | Fernet key was derived from it | Restore the old secret, or set `FERNET_KEY` to the *old derived key* and have users reconnect |
| Patient asks for their data / deletion | Data-rights request | Patient self-serves on *Profile → My data*; for assisted requests use their account. Clinical records are retained de-identified |

## 9. Backups and recovery

- **Database:** regular Postgres backups; test a restore. The schema is fully described by migrations.
- **Documents:** back up `UPLOAD_DIR` with the database — rows reference files by random key, and a restored database without its files shows "file is missing".
- **Redis** holds only caches, locks, idempotency keys, rate-limit counters and the Celery queue; losing it loses no clinical data. Messages are already in the database outbox and are re-driven by the sweep; scheduled jobs simply run again on their next tick. At worst a one-off calendar sync task is lost and can be re-triggered by re-confirming or rescheduling.

## 10. Housekeeping tools

| Command (from `backend/`) | Purpose |
|---|---|
| `python -m app.seed` | Admin (+ demo accounts outside production) and the slot window; idempotent |
| `python -m app.refdata …` | Load/extend drug and ICD data |
| `PYTHONPATH=. python tools/e2e_journey.py` | 68-check journey through the real cookie/CSRF path |
| `PYTHONPATH=. python -m tools.eval_llm` | Score a live AI provider on the triage cases |
| `PYTHONPATH=. python -m tools.gen_api_docs` | Regenerate [api-reference.md](api-reference.md) |
| `PYTHONPATH=. python -m tools.gen_config_docs` | Regenerate [configuration.md](configuration.md) |
| `alembic check` | Fail if models and migrations disagree |

## 11. Capacity and scaling

Slot booking contends only on the single `slots` row being booked, so throughput scales with web workers; see [ARCHITECTURE §9](../ARCHITECTURE.md). Practical limits you will meet first: the AI provider's rate limit (the circuit breaker protects users), SMS/WhatsApp provider throughput, and disk for documents.
