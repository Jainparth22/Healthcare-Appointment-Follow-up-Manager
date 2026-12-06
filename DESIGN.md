# DESIGN.md — Healthcare Appointment & Follow-up Manager

This design note covers four hard problems:
double-booking prevention, slot-hold mechanism, doctor-leave conflict handling,
and notification-failure handling. It also states how the system degrades when
external dependencies (LLM, email, calendar, Redis) are unavailable. Deeper
material: [ARCHITECTURE.md](ARCHITECTURE.md) and the [docs/](docs/README.md) set.

## Model: inventory vs. record

Concurrency and clinical data are deliberately split across two tables:

- **`slots`** — the *inventory / concurrency* unit: `(doctor_id, start_time)`,
  `status ∈ {free, held, booked, blocked}`, `held_by`, `hold_expires_at`,
  `version`. A unique constraint on `(doctor_id, start_time)` makes slot
  generation idempotent and is the last-resort integrity net.
- **`appointments`** — the *clinical record*: symptoms, notes, summaries,
  calendar event IDs, `status ∈ {holding, confirmed, completed, cancelled,
  expired, no_show}`, referencing one slot.

Racing happens only on `slots`; clinical writes never contend, so every state
transition is cheap and race-safe.

## Double-booking prevention (layered, lock-free CAS)

A booking is a **compare-and-swap** — one atomic UPDATE whose row-count *is* the
verdict — guarded by three independent layers:

1. **L1 — Redis lock** (`SET lock:slot:{id} <token> NX PX 5000`) before the CAS:
   fast cross-worker rejection and a clean 409 under bursts. An *optimization
   only*: if Redis is down it **fails open** and correctness still holds.
2. **L2 — the CAS (the guarantee):**
   `UPDATE slots SET status='held', held_by=:p, hold_expires_at=:exp,
   version=version+1 WHERE id=:id AND status='free'`.
   `rowcount == 1` → the caller won; `0` → someone else won → **409**. No
   `SELECT ... FOR UPDATE`, no application locks, **identical behaviour on
   SQLite and Postgres**: the row's `status` can satisfy `= 'free'` for exactly
   one UPDATE.
3. **L3 — unique `(doctor_id, start_time)`** — a structural net that makes a
   duplicate physically impossible even if the layers above were bypassed.

Because the guarantee lives in the database row, not in Redis or Python, it does
not depend on any single process or on Postgres-only features. Confirm, cancel,
reschedule, hold-expiry and completion use the *same* CAS pattern with different
`WHERE` guards, so the whole lifecycle is race-safe by construction.

**Idempotency:** hold, confirm, cancel, reschedule and complete accept an
`Idempotency-Key`; the first outcome is cached and replayed on retry. Without
Redis this is a no-op — safe, because the CAS already prevents duplicate state.

## Slot-hold mechanism (two-phase)

Booking is two-phase so the slot is genuinely reserved while the patient fills
in symptoms and reviews the pre-visit summary:

1. `POST /hold` → L1 lock + L2 CAS `free→held` with
   `hold_expires_at = now + HOLD_MINUTES`, then create the `holding` appointment
   (rejecting overlapping or excessive bookings by the same patient).
2. Patient submits symptoms → pre-visit summary generated and stored.
3. `POST /confirm` → CAS `held→booked` **guarded by `held_by = :p AND
   hold_expires_at > now`**. If the hold expired or was taken, `rowcount == 0`
   → 409 with a "re-pick a slot" prompt; otherwise the appointment becomes
   `confirmed` and email + calendar jobs are enqueued.

A **Celery Beat** sweep (every 60s) returns abandoned holds to inventory
(`status='free'` where `held` and expired) and marks the appointment `expired`.
Any freed slot is offered to the waitlist by *holding* it for the first matching
patient, so the same CAS rules apply.

## Doctor-leave conflict handling

`POST /api/admin/doctors/{id}/leave` records the date (unique
`(doctor_id, leave_date)` → idempotent), then in one transaction: cancels every
`held`/`booked` appointment that day (detaching the slot), flips those slots to
`blocked`, and requests calendar deletions. Afterwards each affected patient is
emailed with the nearest alternative slots and paid bookings are refunded.
Partial-day absences use the same cascade over their time window. Removing a
leave or absence reopens only slots no other leave or absence still covers.

## Notification-failure handling (at-least-once outbox)

Email is not sent inline. A message is written to `email_outbox` with a unique
`dedupe_key`, then a worker claims the row and sends it. On failure `attempts`
rises until `max_attempts`, after which the row is `dead` (visible to admins).
A Beat sweep runs every 120s. Delivery is at-least-once, not exactly-once: a
crash after the mail server accepts a message resends it. The row is written
after the booking commits, so a crash between the two loses that message.

## Graceful degradation

Every external dependency has a safe fallback so the core booking flow never
breaks: **LLM** → deterministic rule-based urgency / templated summary, stored
with `status='fallback'`; **email** → console backend; **calendar** → logged
no-op when unconfigured; **Redis** → cache, locks and rate-limiting no-op, and
Celery runs tasks eagerly in-process. The system runs with **zero external
infrastructure** locally yet scales to Redis + Celery + Postgres unchanged.

**AI is advisory:** urgency is `max(AI, rules)`, the medication schedule comes
from the structured prescription (never AI text), drafts are validated, symptom
text goes to the provider only with patient consent, and a doctor approves each
summary before the patient sees it.
