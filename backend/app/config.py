"""Application settings.

Everything is env-driven (pydantic-settings). Safe defaults let the whole
app run with ZERO external infrastructure: SQLite, Celery eager mode, no-op
cache, LLM fallback and console email. Set real values in `.env` for prod.
"""
from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_SECRET = "dev-secret-change-me-in-production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # ---- Application ----
    APP_NAME: str = "Healthcare Appointment & Follow-up Manager"
    ENV: str = "development"
    DEBUG: bool = True
    LOG_LEVEL: str = "INFO"
    SECRET_KEY: str = DEFAULT_SECRET
    BASE_URL: str = "http://localhost:8000"
    # IANA timezone the clinic's working hours are expressed in.
    CLINIC_TZ: str = "Asia/Kolkata"

    # ---- Database (single switch: SQLite dev/tests, Postgres deploy) ----
    DATABASE_URL: str = "sqlite:///./hcv.db"

    # ---- Auth / JWT ----
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 1 day
    COOKIE_NAME: str = "hcv_access"
    CSRF_COOKIE_NAME: str = "hcv_csrf"
    COOKIE_SECURE: bool = False  # True behind HTTPS in prod

    # ---- Redis ----
    REDIS_URL: str = "redis://localhost:6379/0"

    # ---- Celery ----
    # Empty broker/backend fall back to REDIS_URL (see properties below).
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""
    # Eager mode runs tasks inline in-process (no broker needed) — great for
    # local dev and tests. Set false + run a worker for the real topology.
    CELERY_TASK_ALWAYS_EAGER: bool = True

    # ---- Booking / slots ----
    HOLD_MINUTES: int = 10          # how long a slot stays reserved during form-fill
    MAX_ACTIVE_HOLDS: int = 3       # unconfirmed slots one patient may hold at once
    SLOT_WINDOW_DAYS: int = 60      # rolling horizon of pre-generated slots
    LOCK_TTL_MS: int = 5000         # Redis slot-lock TTL
    MAX_ACTIVE_APPOINTMENTS: int = 5    # per patient (holding + confirmed)
    CANCEL_CUTOFF_HOURS: int = 4        # cancelling later than this is flagged late_cancel
    NO_SHOW_GRACE_MINUTES: int = 15     # a visit may be marked no-show this long after its start
    WAITLIST_MAX_ACTIVE: int = 5
    COMPLETE_EARLY_GRACE_MINUTES: int = 60  # a visit may be completed this long before its start

    # ---- LLM ----
    LLM_PROVIDER: str = "gemini"    # gemini | anthropic
    LLM_TIMEOUT_SECONDS: float = 12.0
    LLM_BREAKER_THRESHOLD: int = 3      # consecutive failures before skipping the LLM
    LLM_BREAKER_COOLDOWN_SECONDS: float = 60.0
    # Post-visit AI drafts reach the patient only after a doctor approves them.
    REQUIRE_SUMMARY_APPROVAL: bool = True
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.6-flash"
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-5-5"

    # ---- Email ----
    EMAIL_BACKEND: str = "console"  # console | smtp | sendgrid
    EMAIL_FROM: str = "clinic@example.com"
    EMAIL_FROM_NAME: str = "City Clinic"
    EMAIL_MAX_ATTEMPTS: int = 5
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    SENDGRID_API_KEY: str = ""

    # ---- Payments. PAYMENTS_ENABLED=false (default) keeps booking free. ----
    PAYMENTS_ENABLED: bool = False
    PAYMENT_PROVIDER: str = "mock"  # mock | razorpay
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""

    # ---- Privacy / policy ----
    # Symptom/notes text goes to a third-party LLM only for patients who opted in.
    REQUIRE_AI_CONSENT: bool = True
    SUMMARY_NUDGE_HOURS: int = 4  # remind a doctor about drafts waiting longer than this

    # ---- Invoices ----
    CLINIC_GSTIN: str = ""
    CLINIC_ADDRESS: str = ""
    GST_RATE_PERCENT: float = 0.0  # healthcare services are normally exempt (0)

    # ---- Documents / metrics ----
    UPLOAD_DIR: str = "./uploads"
    MAX_UPLOAD_MB: int = 5
    METRICS_TOKEN: str = ""  # empty = /metrics disabled

    # ---- SMS / WhatsApp (Twilio). SMS_BACKEND=console just prints. ----
    SMS_BACKEND: str = "console"  # console | twilio
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_FROM: str = ""
    TWILIO_WHATSAPP_FROM: str = ""

    # ---- Google Calendar ----
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/integrations/google/callback"
    GOOGLE_CALENDAR_ID: str = "primary"
    # Fernet key for encrypting OAuth refresh tokens at rest. Derived from
    # SECRET_KEY when unset so the app runs out-of-the-box; set explicitly in prod.
    FERNET_KEY: str = ""

    # ---- Rate limiting ----
    RATE_LIMIT_ENABLED: bool = True

    # ---- Seed / demo ----
    SEED_ADMIN_EMAIL: str = "admin@clinic.test"
    SEED_ADMIN_PASSWORD: str = "admin12345"
    # In production the demo doctor and patient (public passwords) are created only if true.
    SEED_DEMO: bool = False

    # ---------- Derived helpers ----------
    @property
    def is_production(self) -> bool:
        return self.ENV.strip().lower() == "production"

    def require_safe_secret(self) -> None:
        """Refuse to run a deployment with a missing, public or short signing key."""
        deployed = self.is_production or not self.is_sqlite
        weak = self.SECRET_KEY == DEFAULT_SECRET or len(self.SECRET_KEY) < 32
        if deployed and weak:
            raise RuntimeError(
                "SECRET_KEY must be set to at least 32 random characters when ENV=production "
                "or a server database is used."
            )

    @property
    def celery_broker(self) -> str:
        return self.CELERY_BROKER_URL or self.REDIS_URL

    @property
    def celery_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.REDIS_URL

    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")

    @property
    def fernet_key(self) -> bytes:
        """A valid 32-byte urlsafe-base64 Fernet key.

        Uses FERNET_KEY when provided, else deterministically derives one from
        SECRET_KEY so encryption works with zero configuration.
        """
        if self.FERNET_KEY:
            return self.FERNET_KEY.encode()
        digest = hashlib.sha256(self.SECRET_KEY.encode()).digest()
        return base64.urlsafe_b64encode(digest)


_DEFAULT_SECRET = "dev-secret-change-me-in-production"


def production_problems(s: "Settings") -> list[str]:
    """Unsafe settings that must never reach production."""
    problems: list[str] = []
    if s.SECRET_KEY == _DEFAULT_SECRET or len(s.SECRET_KEY) < 32:
        problems.append("SECRET_KEY must be a unique random value of at least 32 characters")
    if s.DEBUG:
        problems.append("DEBUG must be false")
    if not s.COOKIE_SECURE:
        problems.append("COOKIE_SECURE must be true (cookies are served over HTTPS)")
    if s.SEED_ADMIN_PASSWORD == "admin12345":
        problems.append("SEED_ADMIN_PASSWORD still has the demo default")
    if s.is_sqlite:
        problems.append("DATABASE_URL points at SQLite; use Postgres in production")
    if getattr(s, "PAYMENTS_ENABLED", False) and getattr(s, "PAYMENT_PROVIDER", "") == "mock":
        problems.append("PAYMENT_PROVIDER=mock lets anyone book for free; use a real provider")
    return problems


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
