# Configuration reference

> **Generated** by `backend/tools/gen_config_docs.py` — do not edit by hand. Defaults and the *Editable* column
> are read from the code; a test fails if a setting is undocumented or this file is stale.

Every setting is an environment variable (or a line in `backend/.env`). **Nothing is required to start**: the defaults run the whole
app with zero external services. Copy `backend/.env.example` to `backend/.env` to begin.

**72 settings.** The ones marked ✎ are *operational* and can also be changed live by an admin at `/admin/settings` (no restart; changes are audited). Everything else — secrets, keys, URLs, security flags — can only be changed in the environment, by design.

## Application & security

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `APP_NAME` | `Healthcare Appointment & Follow-up Manager` | env only | Name shown in the browser title and API docs. |
| `ENV` | `development` | env only | `development` or `production`. In production the app **refuses to start** with unsafe settings (see Operations). |
| `DEBUG` | `true` | env only | Verbose behaviour. Must be `false` in production. |
| `LOG_LEVEL` | `INFO` | env only | Python log level for the structured JSON logs. |
| `SECRET_KEY` | *(none / dev value)* | env only | Signs login tokens and derives the encryption key. Set a unique random value of 32+ characters in production. |
| `BASE_URL` | `http://localhost:8000` | env only | Public address of the app; used in emails, OAuth redirects and one-tap links. |
| `CLINIC_TZ` | `Asia/Kolkata` | env only | Time zone the clinic's working hours are written in (storage is always UTC). |
| `JWT_ALGORITHM` | `HS256` | env only | Token signing algorithm. |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `1440` | env only | How long a login lasts (default one day). Logging out everywhere revokes tokens immediately. |
| `COOKIE_NAME` | `hcv_access` | env only | Name of the session cookie. |
| `CSRF_COOKIE_NAME` | `hcv_csrf` | env only | Name of the CSRF cookie. |
| `COOKIE_SECURE` | `false` | env only | Send cookies only over HTTPS. Must be `true` in production. |
| `FERNET_KEY` | *(none / dev value)* | env only | Encrypts Google refresh tokens at rest. Derived from `SECRET_KEY` when empty. |
| `RATE_LIMIT_ENABLED` | `true` | env only | Turn the Redis rate limiter on or off. |

## Database & infrastructure

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `DATABASE_URL` | *(none / dev value)* | env only | SQLite for development, Postgres for production (`postgresql://user:pass@host/db`). |
| `REDIS_URL` | `redis://localhost:6379/0` | env only | Cache, slot locks, idempotency keys, rate limiting and the Celery broker. Optional: everything degrades safely without it. |
| `CELERY_BROKER_URL` | *(empty)* | env only | Override the Celery broker (defaults to `REDIS_URL`). |
| `CELERY_RESULT_BACKEND` | *(empty)* | env only | Override the Celery result store (defaults to `REDIS_URL`). |
| `CELERY_TASK_ALWAYS_EAGER` | `true` | env only | `true` runs background tasks inline (no worker needed). Set `false` with a real worker + beat. |
| `LOCK_TTL_MS` | `5000` | env only | How long the optional Redis slot lock is held. |
| `UPLOAD_DIR` | `./uploads` | env only | Where patient documents are stored on disk (use a persistent volume). |
| `MAX_UPLOAD_MB` | `5` | env only | Largest document upload accepted. |
| `METRICS_TOKEN` | *(none / dev value)* | env only | Bearer token that unlocks `/metrics`. Empty disables the endpoint. |

## Booking rules

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `HOLD_MINUTES` | `10` | ✎ admin UI | How long a chosen slot stays reserved while the patient fills in the form. |
| `SLOT_WINDOW_DAYS` | `60` | ✎ admin UI | How far ahead slots are generated and bookable. |
| `MAX_ACTIVE_APPOINTMENTS` | `5` | ✎ admin UI | Most appointments (held + confirmed) one patient may have at once. |
| `CANCEL_CUTOFF_HOURS` | `4` | ✎ admin UI | Cancelling closer than this to the start is flagged late and not refunded. |
| `NO_SHOW_GRACE_MINUTES` | `15` | ✎ admin UI | How long after the start time before a patient can be marked a no-show. |
| `COMPLETE_EARLY_GRACE_MINUTES` | `60` | ✎ admin UI | How long before its start a doctor may complete a visit. |
| `WAITLIST_MAX_ACTIVE` | `5` | ✎ admin UI | Most active waitlist entries per patient. |
| `MAX_ACTIVE_HOLDS` | `3` | env only | Most unconfirmed slot holds one patient may have at once (not exact under simultaneous requests). |

## AI & privacy

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `LLM_PROVIDER` | `gemini` | env only | `gemini` or `anthropic`. |
| `GEMINI_API_KEY` | *(none / dev value)* | env only | Enables Gemini. Empty means the offline rule-based fallback is used. |
| `GEMINI_MODEL` | `gemini-3.6-flash` | env only | Gemini model name (verify it against your account). |
| `ANTHROPIC_API_KEY` | *(none / dev value)* | env only | Enables Claude when `LLM_PROVIDER=anthropic`. |
| `ANTHROPIC_MODEL` | `claude-sonnet-5-5` | env only | Claude model name. |
| `LLM_TIMEOUT_SECONDS` | `12.0` | ✎ admin UI | Give up on the AI after this long and use the offline fallback. |
| `LLM_BREAKER_THRESHOLD` | `3` | env only | Consecutive AI failures before the circuit breaker stops calling it. |
| `LLM_BREAKER_COOLDOWN_SECONDS` | `60.0` | env only | How long the breaker stays open before trying the AI again. |
| `REQUIRE_SUMMARY_APPROVAL` | `true` | ✎ admin UI | A doctor must approve AI post-visit summaries before the patient sees them. Keep on. |
| `REQUIRE_AI_CONSENT` | `true` | ✎ admin UI | Send symptom text to the AI only for patients who opted in. |
| `SUMMARY_NUDGE_HOURS` | `4` | ✎ admin UI | Email a doctor about AI drafts waiting longer than this (once a day). |

## Email & messaging

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `EMAIL_BACKEND` | `console` | env only | `console` (prints), `smtp` or `sendgrid`. |
| `EMAIL_FROM` | `clinic@example.com` | env only | Sender address. |
| `EMAIL_FROM_NAME` | `City Clinic` | ✎ admin UI | Clinic name used in emails, invoices and prescriptions. |
| `EMAIL_MAX_ATTEMPTS` | `5` | ✎ admin UI | Delivery attempts before a message is dead-lettered. |
| `SMTP_HOST` | *(empty)* | env only | SMTP server (when `EMAIL_BACKEND=smtp`). |
| `SMTP_PORT` | `587` | env only | SMTP port. |
| `SMTP_USER` | *(empty)* | env only | SMTP username. |
| `SMTP_PASSWORD` | *(none / dev value)* | env only | SMTP password. |
| `SMTP_USE_TLS` | `true` | env only | Use STARTTLS. |
| `SENDGRID_API_KEY` | *(none / dev value)* | env only | SendGrid key (when `EMAIL_BACKEND=sendgrid`). |
| `SMS_BACKEND` | `console` | env only | `console` (prints) or `twilio` for SMS / WhatsApp. |
| `TWILIO_ACCOUNT_SID` | *(none / dev value)* | env only | Twilio account id. |
| `TWILIO_AUTH_TOKEN` | *(none / dev value)* | env only | Twilio auth token. |
| `TWILIO_FROM` | *(empty)* | env only | Twilio SMS sender number (India needs DLT registration). |
| `TWILIO_WHATSAPP_FROM` | *(empty)* | env only | Twilio WhatsApp sender (needs approved message templates for first contact). |

## Payments, invoices & clinic details

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `PAYMENTS_ENABLED` | `false` | ✎ admin UI | Require online payment to confirm bookings with doctors whose fee is above zero. |
| `PAYMENT_PROVIDER` | `mock` | env only | `mock` (development only) or `razorpay`. |
| `RAZORPAY_KEY_ID` | *(empty)* | env only | Razorpay public key id. |
| `RAZORPAY_KEY_SECRET` | *(none / dev value)* | env only | Razorpay secret (verifies checkout signatures). |
| `RAZORPAY_WEBHOOK_SECRET` | *(none / dev value)* | env only | Verifies Razorpay webhooks. |
| `CLINIC_GSTIN` | *(empty)* | ✎ admin UI | Printed on invoices. |
| `CLINIC_ADDRESS` | *(empty)* | ✎ admin UI | Printed on invoices. |
| `GST_RATE_PERCENT` | `0.0` | ✎ admin UI | GST included in invoices. Healthcare services are normally exempt: keep 0 unless advised otherwise. |

## Google Calendar

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `GOOGLE_CLIENT_ID` | *(empty)* | env only | OAuth client id. Empty means calendar sync is a logged no-op. |
| `GOOGLE_CLIENT_SECRET` | *(none / dev value)* | env only | OAuth client secret. |
| `GOOGLE_REDIRECT_URI` | `http://localhost:8000/api/integrations/google/callback` | env only | Must match the redirect registered in Google Cloud. |
| `GOOGLE_CALENDAR_ID` | `primary` | env only | Calendar to write to (`primary`). |

## Demo data

| Setting | Default | Editable | What it does |
|---|---|---|---|
| `SEED_ADMIN_EMAIL` | `admin@clinic.test` | env only | Admin created by `python -m app.seed`. |
| `SEED_ADMIN_PASSWORD` | *(none / dev value)* | env only | Its password. Production seeds no accounts while this is the public demo value. |
| `SEED_DEMO` | `false` | env only | In production, also create the demo doctor, patient and front-desk accounts (their passwords are public). |
