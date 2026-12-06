# Data model

27 tables, one schema for both engines (SQLite in development and tests, Postgres in production). Defined in `backend/app/models.py`; changed only through Alembic migrations (`backend/alembic/versions`).

## 1. The core picture

```mermaid
erDiagram
  USERS ||--o| DOCTOR_PROFILES : "role = doctor"
  USERS ||--o| PATIENT_PROFILES : "health context"
  USERS ||--o{ DEPENDENTS : "family members"
  DOCTOR_PROFILES ||--o{ DOCTOR_WORKING_HOURS : has
  DOCTOR_PROFILES ||--o{ DOCTOR_LEAVES : "whole days"
  DOCTOR_PROFILES ||--o{ DOCTOR_BLOCKS : "partial days"
  DOCTOR_PROFILES ||--o{ SLOTS : owns
  SLOTS ||--o| APPOINTMENTS : "occupied by"
  USERS ||--o{ APPOINTMENTS : "patient"
  APPOINTMENTS ||--o{ APPOINTMENT_EVENTS : "timeline"
  APPOINTMENTS ||--o{ SUMMARIES : "AI drafts (pre/post)"
  APPOINTMENTS ||--o{ PRESCRIPTIONS : produces
  PRESCRIPTIONS ||--o{ MEDICATION_REMINDERS : schedules
  APPOINTMENTS ||--o{ DIAGNOSES : "ICD-10"
  APPOINTMENTS ||--o{ VITALS : measured
  APPOINTMENTS ||--o{ PAYMENTS : paid
  APPOINTMENTS ||--o{ FOLLOW_UPS : "requests"
  DOCTOR_PROFILES ||--o{ WAITLIST : "waited for"
  USERS ||--o{ PATIENT_DOCUMENTS : uploads
  DRUGS ||--o{ DRUG_BRANDS : "sold as"
```

## 2. Tables by purpose

### Identity & people
| Table | Purpose / notable columns |
|---|---|
| `users` | Everyone who can log in. `role` (patient/doctor/admin/staff), `token_version` (bump = revoke every login), `is_active`, `failed_logins` / `locked_until` (lockout), `language`, `notify_channel` |
| `doctor_profiles` | `specialisation`, `slot_duration_min`, `consultation_fee` (minor units), `teleconsult_enabled`, `registration_no`, `qualifications`, `active` |
| `patient_profiles` | Health context: DOB, sex, blood group, `allergies`, `conditions`, `current_medications`, emergency contact, `no_show_count`; privacy: `ai_consent` (+ time), `share_history`; `dose_prefs_json` (the patient's own medicine times) |
| `dependents` | Family members a patient books for (own allergies/conditions) |
| `google_credentials` | Calendar OAuth tokens, **Fernet-encrypted** |

### Scheduling (the concurrency core)
| Table | Purpose / notable columns |
|---|---|
| `doctor_working_hours` | Weekly ranges per doctor (several per day = breaks) |
| `doctor_leaves` | Whole-day leave |
| `doctor_blocks` | Partial-day absence (surgery, conference) |
| **`slots`** | **Inventory.** `status` free/held/booked/blocked, `held_by`, `hold_expires_at`, `version`. The unit that is compare-and-swapped |
| **`appointments`** | **Clinical record.** `status`, snapshot of start/end, symptoms, `intake_json`, notes, `visit_type`, `meeting_url`, `dependent_id`, `checked_in_at`, `cancelled_by`, `late_cancel`, `follow_up_id`, `booked_by_staff_id`, calendar event ids |
| `appointment_events` | Append-only timeline written in the *same transaction* as each state change |
| `waitlist` | Patient + doctor + date range; `waiting → offered → fulfilled/lapsed/cancelled` |
| `follow_ups` | Doctor-requested return visit: due date, reminder count, escalation flag; `pending → booked → done` |

### Clinical content
| Table | Purpose / notable columns |
|---|---|
| `summaries` | Every AI output: `kind` (previsit/postvisit), `provider`, `model`, **`prompt`**, `raw_output`, `data_json`, `status` (ok/fallback), `latency_ms`, `approval_status` (pending/approved), approver, `edited_by_doctor`, `input_hash` (skip regeneration), optional translation |
| `prescriptions` | Structured: medicine, dose, frequency text, parsed times/day, days, instructions |
| `medication_reminders` | One row per dose time; `status`, `sent_at`, `acknowledged_at` (patient tapped "taken") |
| `diagnoses` | ICD code + title per appointment, one primary |
| `vitals` | BP, pulse, temperature, SpO₂, respiratory rate, weight, height, glucose; `source` (clinic/patient), `severity`, `flags_json` |
| `patient_documents` | Metadata for uploaded files (bytes live on disk under a random key) |

### Reference knowledge
| Table | Purpose |
|---|---|
| `drugs` | Generic name (+ normalised `name_key`), class labels, forms/strengths, ATC code, adult `max_daily_mg`, combination flag, `source` (curated/import/admin) |
| `drug_brands` | Brand → drug |
| `drug_interactions` | Pair of drug-or-class keys, `severity` (moderate/major/contraindicated), message |
| `icd_codes` | ICD-10 code, title, chapter, `source` |

### Money, messaging, governance
| Table | Purpose |
|---|---|
| `payments` | Order/payment per appointment: provider, provider ids, amount, `created → paid → refunded` |
| `email_outbox` | **Every outgoing message** (email, SMS, WhatsApp via `channel`): `pending/sent/failed/dead`, attempts, `dedupe_key` |
| `audit_log` | Append-only: actor, action, resource, patient, IP, `detail` (e.g. setting old → new) |
| `app_settings` | Admin overrides of operational settings (key → JSON value) |

## 3. Invariants the database enforces

Constraints do the real work; application code only decides which row to touch.

| Constraint | What it makes impossible |
|---|---|
| `slots (doctor_id, start_time)` unique | A duplicate slot — makes slot generation idempotent and is the last-resort double-booking net |
| `appointments.slot_id` unique (nullable) | Two active appointments on one slot; cancelled/expired ones detach (`slot_id = NULL`) so the slot can be re-booked |
| Guarded `UPDATE … WHERE status = <expected>` | Two requests both winning a state change (the compare-and-swap; row count is the verdict) |
| `doctor_leaves (doctor_id, leave_date)`, `doctor_blocks (…window)` | Marking the same absence twice |
| `medication_reminders (prescription_id, scheduled_at)` | Duplicate reminders when generation runs twice |
| `email_outbox.dedupe_key` | Sending the same message twice |
| `drugs.name_key`, `drug_brands (drug_id, name_key)`, `drug_interactions (a_key, b_key)` | Duplicate reference rows on re-seed or re-import |
| `users.email`, `doctor_profiles.user_id`, `patient_profiles.user_id`, `google_credentials.user_id` | Duplicate identities |
| `patient_documents.storage_key` | File-key collisions |

## 4. Conventions

- **All timestamps are UTC**, via a custom `UTCDateTime` type that behaves identically on SQLite and Postgres. Working hours are interpreted in `CLINIC_TZ` (DST-safe) only when slots are generated.
- **Money** is stored in minor units (paise) as integers.
- **Enums are plain strings**, so migrations never fight a database ENUM type.
- **Portable SQL only** — no engine-specific DDL — so the test suite on SQLite exercises the production schema.
- **Secrets at rest:** only Google tokens are stored, and they are encrypted.

## 5. Data lifecycle

| Data | Kept | Removed when |
|---|---|---|
| Slots, holds | Rolling window | Expired holds freed within a minute; free slots rebuilt when hours change (atomically) |
| Clinical record (appointments, notes, prescriptions, diagnoses, vitals, summaries) | Retained | Never deleted by the app; on patient account deletion it is **de-identified** (the login becomes `deleted-<id>@deleted.invalid`, name "Deleted patient") |
| Documents, profile, family members, waitlist, calendar tokens, queued messages | Until the patient deletes them | Erased on account deletion |
| Audit log, appointment events | Retained | Not deleted by the app (define a retention period for your clinic) |
| Outbox | Retained | Dead letters stay visible to admins |
| Reference data | Until edited | Re-seeding adds missing rows only and never overwrites admin edits |

## 6. Migrations

| Revision | Adds |
|---|---|
| `30dfd433a4e3` baseline | Original schema |
| `ebb571a77796` workflow & safety | Profiles, dependents, events, audit, follow-ups, waitlist, documents, payments; AI approval/consent columns; session-control columns |
| `ee16d85f2472` real-world gaps | Registration number, AI consent, history sharing, dose prefs, partial-day blocks, walk-in marker |
| `a4856ff0c446` settings, drugs, coding, vitals | `app_settings`, drug tables, `icd_codes`, `diagnoses`, `vitals`, `audit_log.detail` |

Every revision was verified by upgrading a database that already contained rows, running `alembic check` (no drift), and a downgrade/upgrade round trip. New non-null columns carry server defaults; existing patients get `ai_consent = false` (privacy-safe) and `share_history = true`. See [operations](operations.md#3-upgrading-an-existing-installation).
