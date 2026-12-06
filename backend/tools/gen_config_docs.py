"""Generate docs/configuration.md: every setting, its default, and whether an admin can change it in the UI.

    cd backend && PYTHONPATH=. python -m tools.gen_config_docs          # rewrite the file
    cd backend && PYTHONPATH=. python -m tools.gen_config_docs --check  # exit 1 if stale

Defaults and the "editable in the admin UI" column are read from the code. Only the
one-line descriptions are written by hand (below); a test fails if a setting has no
description, so a new setting cannot ship undocumented.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile

GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Application & security", [
        ("APP_NAME", "Name shown in the browser title and API docs."),
        ("ENV", "`development` or `production`. In production the app **refuses to start** with unsafe settings (see Operations)."),
        ("DEBUG", "Verbose behaviour. Must be `false` in production."),
        ("LOG_LEVEL", "Python log level for the structured JSON logs."),
        ("SECRET_KEY", "Signs login tokens and derives the encryption key. Set a unique random value of 32+ characters in production."),
        ("BASE_URL", "Public address of the app; used in emails, OAuth redirects and one-tap links."),
        ("CLINIC_TZ", "Time zone the clinic's working hours are written in (storage is always UTC)."),
        ("JWT_ALGORITHM", "Token signing algorithm."),
        ("ACCESS_TOKEN_EXPIRE_MINUTES", "How long a login lasts (default one day). Logging out everywhere revokes tokens immediately."),
        ("COOKIE_NAME", "Name of the session cookie."),
        ("CSRF_COOKIE_NAME", "Name of the CSRF cookie."),
        ("COOKIE_SECURE", "Send cookies only over HTTPS. Must be `true` in production."),
        ("FERNET_KEY", "Encrypts Google refresh tokens at rest. Derived from `SECRET_KEY` when empty."),
        ("RATE_LIMIT_ENABLED", "Turn the Redis rate limiter on or off."),
    ]),
    ("Database & infrastructure", [
        ("DATABASE_URL", "SQLite for development, Postgres for production (`postgresql://user:pass@host/db`)."),
        ("REDIS_URL", "Cache, slot locks, idempotency keys, rate limiting and the Celery broker. Optional: everything degrades safely without it."),
        ("CELERY_BROKER_URL", "Override the Celery broker (defaults to `REDIS_URL`)."),
        ("CELERY_RESULT_BACKEND", "Override the Celery result store (defaults to `REDIS_URL`)."),
        ("CELERY_TASK_ALWAYS_EAGER", "`true` runs background tasks inline (no worker needed). Set `false` with a real worker + beat."),
        ("LOCK_TTL_MS", "How long the optional Redis slot lock is held."),
        ("UPLOAD_DIR", "Where patient documents are stored on disk (use a persistent volume)."),
        ("MAX_UPLOAD_MB", "Largest document upload accepted."),
        ("METRICS_TOKEN", "Bearer token that unlocks `/metrics`. Empty disables the endpoint."),
    ]),
    ("Booking rules", [
        ("HOLD_MINUTES", "How long a chosen slot stays reserved while the patient fills in the form."),
        ("SLOT_WINDOW_DAYS", "How far ahead slots are generated and bookable."),
        ("MAX_ACTIVE_APPOINTMENTS", "Most appointments (held + confirmed) one patient may have at once."),
        ("CANCEL_CUTOFF_HOURS", "Cancelling closer than this to the start is flagged late and not refunded."),
        ("NO_SHOW_GRACE_MINUTES", "How long after the start time before a patient can be marked a no-show."),
        ("COMPLETE_EARLY_GRACE_MINUTES", "How long before its start a doctor may complete a visit."),
        ("WAITLIST_MAX_ACTIVE", "Most active waitlist entries per patient."),
        ("MAX_ACTIVE_HOLDS", "Most unconfirmed slot holds one patient may have at once (not exact under simultaneous requests)."),
    ]),
    ("AI & privacy", [
        ("LLM_PROVIDER", "`gemini` or `anthropic`."),
        ("GEMINI_API_KEY", "Enables Gemini. Empty means the offline rule-based fallback is used."),
        ("GEMINI_MODEL", "Gemini model name (verify it against your account)."),
        ("ANTHROPIC_API_KEY", "Enables Claude when `LLM_PROVIDER=anthropic`."),
        ("ANTHROPIC_MODEL", "Claude model name."),
        ("LLM_TIMEOUT_SECONDS", "Give up on the AI after this long and use the offline fallback."),
        ("LLM_BREAKER_THRESHOLD", "Consecutive AI failures before the circuit breaker stops calling it."),
        ("LLM_BREAKER_COOLDOWN_SECONDS", "How long the breaker stays open before trying the AI again."),
        ("REQUIRE_SUMMARY_APPROVAL", "A doctor must approve AI post-visit summaries before the patient sees them. Keep on."),
        ("REQUIRE_AI_CONSENT", "Send symptom text to the AI only for patients who opted in."),
        ("SUMMARY_NUDGE_HOURS", "Email a doctor about AI drafts waiting longer than this (once a day)."),
    ]),
    ("Email & messaging", [
        ("EMAIL_BACKEND", "`console` (prints), `smtp` or `sendgrid`."),
        ("EMAIL_FROM", "Sender address."),
        ("EMAIL_FROM_NAME", "Clinic name used in emails, invoices and prescriptions."),
        ("EMAIL_MAX_ATTEMPTS", "Delivery attempts before a message is dead-lettered."),
        ("SMTP_HOST", "SMTP server (when `EMAIL_BACKEND=smtp`)."),
        ("SMTP_PORT", "SMTP port."),
        ("SMTP_USER", "SMTP username."),
        ("SMTP_PASSWORD", "SMTP password."),
        ("SMTP_USE_TLS", "Use STARTTLS."),
        ("SENDGRID_API_KEY", "SendGrid key (when `EMAIL_BACKEND=sendgrid`)."),
        ("SMS_BACKEND", "`console` (prints) or `twilio` for SMS / WhatsApp."),
        ("TWILIO_ACCOUNT_SID", "Twilio account id."),
        ("TWILIO_AUTH_TOKEN", "Twilio auth token."),
        ("TWILIO_FROM", "Twilio SMS sender number (India needs DLT registration)."),
        ("TWILIO_WHATSAPP_FROM", "Twilio WhatsApp sender (needs approved message templates for first contact)."),
    ]),
    ("Payments, invoices & clinic details", [
        ("PAYMENTS_ENABLED", "Require online payment to confirm bookings with doctors whose fee is above zero."),
        ("PAYMENT_PROVIDER", "`mock` (development only) or `razorpay`."),
        ("RAZORPAY_KEY_ID", "Razorpay public key id."),
        ("RAZORPAY_KEY_SECRET", "Razorpay secret (verifies checkout signatures)."),
        ("RAZORPAY_WEBHOOK_SECRET", "Verifies Razorpay webhooks."),
        ("CLINIC_GSTIN", "Printed on invoices."),
        ("CLINIC_ADDRESS", "Printed on invoices."),
        ("GST_RATE_PERCENT", "GST included in invoices. Healthcare services are normally exempt: keep 0 unless advised otherwise."),
    ]),
    ("Google Calendar", [
        ("GOOGLE_CLIENT_ID", "OAuth client id. Empty means calendar sync is a logged no-op."),
        ("GOOGLE_CLIENT_SECRET", "OAuth client secret."),
        ("GOOGLE_REDIRECT_URI", "Must match the redirect registered in Google Cloud."),
        ("GOOGLE_CALENDAR_ID", "Calendar to write to (`primary`)."),
    ]),
    ("Demo data", [
        ("SEED_ADMIN_EMAIL", "Admin created by `python -m app.seed`."),
        ("SEED_ADMIN_PASSWORD", "Its password. Production seeds no accounts while this is the public demo value."),
        ("SEED_DEMO", "In production, also create the demo doctor, patient and front-desk accounts (their passwords are public)."),
    ]),
]
DESCRIPTIONS = {k: d for _g, items in GROUPS for k, d in items}
_SECRET = re.compile(r"(KEY|SECRET|PASSWORD|TOKEN|DATABASE_URL|SID)$|^SECRET_KEY$|^SMTP_PASSWORD$")


def _fmt_default(key: str, value) -> str:
    if _SECRET.search(key) and key != "COOKIE_SECURE":
        return "*(none / dev value)*"
    if value == "":
        return "*(empty)*"
    if isinstance(value, bool):
        return "`true`" if value else "`false`"
    return f"`{value}`"


def render() -> str:
    from app.config import Settings
    from app.services.runtime_settings import REGISTRY

    editable = {d.key: d for d in REGISTRY}
    fields = Settings.model_fields
    missing = sorted(set(fields) - set(DESCRIPTIONS))
    extra = sorted(set(DESCRIPTIONS) - set(fields))
    if missing or extra:
        raise SystemExit(f"configuration docs out of sync - undocumented: {missing}; no longer exist: {extra}")

    out = [
        "# Configuration reference",
        "",
        "> **Generated** by `backend/tools/gen_config_docs.py` — do not edit by hand. Defaults and the *Editable* column",
        "> are read from the code; a test fails if a setting is undocumented or this file is stale.",
        "",
        "Every setting is an environment variable (or a line in `backend/.env`). **Nothing is required to start**: the defaults run the whole",
        "app with zero external services. Copy `backend/.env.example` to `backend/.env` to begin.",
        "",
        f"**{len(fields)} settings.** The ones marked ✎ are *operational* and can also be changed live by an admin at `/admin/settings` "
        "(no restart; changes are audited). Everything else — secrets, keys, URLs, security flags — can only be changed in the environment, by design.",
        "",
    ]
    for group, items in GROUPS:
        out += [f"## {group}", "", "| Setting | Default | Editable | What it does |", "|---|---|---|---|"]
        for key, desc in items:
            mark = "✎ admin UI" if key in editable else "env only"
            out.append(f"| `{key}` | {_fmt_default(key, fields[key].default)} | {mark} | {desc} |")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _standalone() -> int:
    os.environ.setdefault("DATABASE_URL", "sqlite:///" + pathlib.Path(tempfile.mkdtemp(), "c.db").as_posix())
    text = render()
    target = pathlib.Path(__file__).resolve().parents[2] / "docs" / "configuration.md"
    if "--check" in sys.argv:
        if (target.read_text(encoding="utf-8") if target.exists() else "") != text:
            print("docs/configuration.md is stale: run `PYTHONPATH=. python -m tools.gen_config_docs`")
            return 1
        print("docs/configuration.md is up to date")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    sys.exit(_standalone())
