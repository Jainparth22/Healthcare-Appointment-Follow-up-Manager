# API reference

> **Generated** by `backend/tools/gen_api_docs.py` from the running application — do not edit by hand.
> A test fails if this file is out of date. Interactive version: `/docs` (Swagger) on a running server.

**101 endpoints.** "Who can call it" is measured by calling every endpoint as each role.

## How to call the API

| Topic | Rule |
|---|---|
| Authentication | `Authorization: Bearer <jwt>` (get one from `POST /api/auth/login`), or the httpOnly session cookie the website uses. |
| CSRF | Cookie-authenticated writes must send the `X-CSRF-Token` header (value of the `hcv_csrf` cookie). Bearer requests are exempt. |
| Idempotency | `hold`, `confirm`, `cancel`, `reschedule`, `complete` and leave accept an `Idempotency-Key` header; a retry replays the first result. |
| Errors | JSON `{"detail": "..."}`. `401` not signed in / revoked · `402` payment required · `403` role or ownership · `404` not found · `409` conflict (slot taken, state changed, safety warning) · `422` invalid input. |
| Roles | `patient`, `doctor`, `admin`, `staff` (front desk). Ownership is also enforced inside handlers (a doctor cannot open another doctor's visit; a patient cannot read someone else's document). |
| Rate limits | Login, register, forgot-password, booking and AI endpoints are rate-limited (Redis token bucket; fails open if Redis is down). |

## Authentication

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/auth/change-password` | any signed-in user | Change password (needs the current one); signs out other devices. |
| `POST` | `/api/auth/forgot` | public | Always answers 200 so the endpoint cannot be used to discover accounts. |
| `POST` | `/api/auth/login` | public | Sign in; sets the session cookie and returns a bearer token. Five failures lock the account for 15 minutes. |
| `POST` | `/api/auth/logout` | public | Clear this browser's session cookies. |
| `POST` | `/api/auth/logout-all` | any signed-in user | Revoke every token issued to this account (all devices). |
| `GET` | `/api/auth/me` | any signed-in user | The signed-in user. |
| `POST` | `/api/auth/register` | public | Create a patient account (other roles are created by an admin). |
| `POST` | `/api/auth/reset` | public (signed reset token) | Set a new password using a single-use reset token; signs out every device. |

## Doctors & availability

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/doctors` | any signed-in user | Search active doctors (optionally by specialisation). |
| `GET` | `/api/doctors/{doctor_id}` | any signed-in user | A doctor's profile and working hours. |
| `GET` | `/api/doctors/{doctor_id}/slots` | any signed-in user | Free slots for a date (clinic time zone). |

## Patient: appointments

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/appointments/hold` | patient | Reserve a free slot for the patient (or a family member) for the hold time. |
| `GET` | `/api/appointments/mine` | patient | Rich list for the patient portal: doctor, times, symptoms, and — when available — the pre/post-visit summaries and the prescription schedule. |
| `GET` | `/api/appointments/notifications` | patient | Everything the outbox has sent to this patient, newest first. |
| `POST` | `/api/appointments/{appointment_id}/cancel` | patient | Cancel an appointment; late cancellations are flagged and not refunded. |
| `POST` | `/api/appointments/{appointment_id}/confirm` | patient | Confirm a held slot (402 if a fee is required and unpaid). |
| `POST` | `/api/appointments/{appointment_id}/reschedule` | patient | Move to another slot with the same doctor. |
| `POST` | `/api/appointments/{appointment_id}/symptoms` | patient | Attach symptoms and generate the pre-visit summary (LLM + fallback). |

## Doctor: visits

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/visits/appointments/{appointment_id}/amend` | doctor | Correct the notes of a completed visit and regenerate the draft. |
| `POST` | `/api/visits/appointments/{appointment_id}/check-prescription` | doctor | Run the safety check without saving anything (the form calls this live). |
| `POST` | `/api/visits/appointments/{appointment_id}/complete` | doctor | Complete a visit **atomically**. |
| `GET` | `/api/visits/appointments/{appointment_id}/previsit` | doctor | The AI pre-visit summary for an appointment. |
| `GET` | `/api/visits/appointments/{appointment_id}/summary` | doctor | The latest post-visit summary (draft or approved) for the doctor to review. |
| `POST` | `/api/visits/appointments/{appointment_id}/summary/approve` | doctor | Approve (optionally after editing) the pending draft and release it to the patient. |
| `GET` | `/api/visits/pending-approvals` | doctor | Completed visits whose AI summary still waits for this doctor's approval. |
| `GET` | `/api/visits/schedule` | doctor | The doctor's holding/confirmed visits with urgency, red flags and vitals status. |

## Patient: profile, family, data rights

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/profile` | patient | The patient's health profile, privacy choices and reminder preferences. |
| `PUT` | `/api/profile` | patient | Update profile, AI consent, history sharing, language, reminder channel and daily dose times. |
| `POST` | `/api/profile/delete-account` | patient | Anonymise the account and erase personal data the clinic need not keep. |
| `GET` | `/api/profile/dependents` | patient | Family members the patient books for. |
| `POST` | `/api/profile/dependents` | patient | Add a family member (max 10). |
| `DELETE` | `/api/profile/dependents/{dependent_id}` | patient | Remove a family member. |
| `GET` | `/api/profile/export` | patient | Everything the clinic holds about you, as JSON (data portability). |

## Workflow: follow-ups, waitlist, front desk, reminders

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/appointments/{appointment_id}/timeline` | any signed-in user | Ordered event history of an appointment (patient, treating doctor, admin or staff). |
| `GET` | `/api/doctor/followups` | doctor | The doctor's pending follow-ups (patients who have not booked yet). |
| `GET` | `/api/followups` | patient | The patient's follow-ups with due dates and status. |
| `GET` | `/api/reminders/mine` | patient | Upcoming + recent doses and a simple adherence figure for the last 14 days. |
| `POST` | `/api/reminders/{reminder_id}/ack` | patient | Mark a medicine dose as taken. |
| `POST` | `/api/staff/appointments/{appointment_id}/check-in` | doctor, admin, staff | Check a patient in (owning doctor, admin or staff). |
| `POST` | `/api/staff/appointments/{appointment_id}/no-show` | doctor, admin, staff | Mark a no-show after the grace period; emails the patient. |
| `GET` | `/api/staff/doctors/{doctor_id}/slots` | admin, staff | Free slots for the desk, including ones that started in the last 30 minutes. |
| `GET` | `/api/staff/today` | doctor, admin, staff | Every active appointment today (clinic time). |
| `POST` | `/api/staff/walk-in` | admin, staff | Book (and optionally check in) a patient who is at the desk or on the phone. |
| `GET` | `/api/visits/appointments/{appointment_id}/brief` | doctor | One-page brief: who, why, red flags, context, and what happened before. |
| `GET` | `/api/waitlist` | patient | The patient's active waitlist entries. |
| `POST` | `/api/waitlist` | patient | Join a doctor's waitlist for a date range. |
| `DELETE` | `/api/waitlist/{entry_id}` | patient | Leave a waitlist. |

## AI helpers

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/ai/ask` | patient | Questions about the patient's OWN visit, answered only from the doctor-approved record. |
| `POST` | `/api/ai/draft-notes` | doctor | Doctor shorthand -> structured notes. |
| `POST` | `/api/ai/recommend` | patient | Which kind of doctor should I see? |

## Clinical reference & vitals

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/appointments/{appointment_id}/vitals` | patient | Home readings (BP cuff, thermometer, oximeter) before a visit; labelled as patient-reported. |
| `GET` | `/api/profile/vitals` | patient | The patient's own readings over time (for charts / trends). |
| `GET` | `/api/reference/drugs` | doctor, admin, staff | Autocomplete over drug generics and brands (needs 2+ characters). |
| `GET` | `/api/reference/icd` | doctor, admin | Search ICD-10 by code prefix or title. |
| `GET` | `/api/visits/appointments/{appointment_id}/vitals` | doctor, admin, staff | Vitals recorded for an appointment. |
| `POST` | `/api/visits/appointments/{appointment_id}/vitals` | doctor, admin, staff | Record vitals (validated; critical values email the doctor). |

## Admin: drug & ICD reference data

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/admin/reference/drugs` | admin | Add or update one drug (classes, brands, ATC code, daily maximum). |
| `POST` | `/api/admin/reference/import-drugs` | admin | Bulk-import drugs from a CSV (max 5 MB). |
| `POST` | `/api/admin/reference/import-icd` | admin | Bulk-import ICD-10 codes from a CSV (max 5 MB). |
| `POST` | `/api/admin/reference/interactions` | admin | Add or update a drug-interaction rule (moderate / major / contraindicated). |
| `POST` | `/api/admin/reference/seed` | admin | Insert any missing starter drugs, rules and ICD codes (never overwrites edits). |
| `GET` | `/api/admin/reference/summary` | admin | How much reference data is loaded, by source. |

## Admin: doctors, leave, stats

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/admin/appointments` | admin | List appointments (optionally by status) with patient and doctor names. |
| `GET` | `/api/admin/doctors` | admin | List all doctor profiles. |
| `POST` | `/api/admin/doctors` | admin | Create a doctor account + profile (registration number, fee, video visits, working hours). |
| `GET` | `/api/admin/doctors/{doctor_id}` | admin | One doctor with working hours and leave days. |
| `PATCH` | `/api/admin/doctors/{doctor_id}` | admin | Edit a doctor (specialisation, slot length, fee, registration number, active). |
| `POST` | `/api/admin/doctors/{doctor_id}/leave` | admin | Mark a whole day of leave: cancels that day's bookings, refunds, emails patients with alternative slots. |
| `DELETE` | `/api/admin/doctors/{doctor_id}/leave/{leave_date}` | admin | Cancel a leave day and reopen its slots. |
| `PUT` | `/api/admin/doctors/{doctor_id}/working-hours` | admin | Replace weekly working hours (future free slots are rebuilt atomically). |
| `GET` | `/api/admin/outbox` | admin | Message delivery view / dead-letter queue. |
| `GET` | `/api/admin/patients` | admin | List patients (the read is audited). |
| `GET` | `/api/admin/stats` | admin | Dashboard totals and recent appointments. |

## Admin: staff, audit, analytics, absences

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/admin/analytics` | admin | Clinic KPIs for a period: bookings, no-show and cancellation rates, utilisation, AI fallback rate, follow-up conversion, revenue, top diagnoses. |
| `GET` | `/api/admin/audit` | admin | Browse the audit log (who viewed or changed which record), newest first. |
| `GET` | `/api/admin/doctors/{doctor_id}/blocks` | admin | List a doctor's partial-day absences. |
| `POST` | `/api/admin/doctors/{doctor_id}/blocks` | admin | Partial-day absence (surgery, conference): cancels overlapping bookings and blocks the window. |
| `DELETE` | `/api/admin/doctors/{doctor_id}/blocks/{block_id}` | admin | Remove a partial-day absence and reopen its slots (the waitlist is offered them). |
| `POST` | `/api/admin/staff` | admin | Front-desk account: can view today's list, check patients in, mark no-shows. |
| `PATCH` | `/api/admin/users/{user_id}/active` | admin | (De)activate an account. |

## Admin: clinic settings

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/admin/settings` | admin | All editable clinic settings with current value, default and bounds. |
| `PUT` | `/api/admin/settings` | admin | All-or-nothing: if any value is invalid nothing is changed. |
| `DELETE` | `/api/admin/settings/{key}` | admin | Reset one setting to its environment default. |

## Payments

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `POST` | `/api/payments/appointments/{appointment_id}/mock-pay` | patient | Simulated checkout for the ``mock`` provider (dev/demo). |
| `POST` | `/api/payments/appointments/{appointment_id}/order` | patient | Create (or reuse) the payment order for a held appointment. |
| `GET` | `/api/payments/mine` | patient | The patient's payments. |
| `POST` | `/api/payments/verify` | patient | Verify a completed checkout (server-side HMAC signature). |
| `POST` | `/api/payments/webhook` | payment provider (HMAC signature) | Provider -> us. |

## Documents

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/documents` | patient | The patient's uploaded documents. |
| `POST` | `/api/documents` | patient | Upload a PDF/PNG/JPEG (type checked by content, max 5 MB). |
| `DELETE` | `/api/documents/{doc_id}` | patient | Delete one of your documents (file and record). |
| `GET` | `/api/documents/{doc_id}/download` | any signed-in user | Download a document (owner, or a doctor treating the patient; audited). |

## Printable pages & metrics

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/metrics` | metrics token (404 unless METRICS_TOKEN is set) | Prometheus text format. |
| `GET` | `/print/invoice/{payment_id}` | any signed-in user | Printable invoice (GST split if configured; credit note if refunded). |
| `GET` | `/print/prescription/{appointment_id}` | any signed-in user | Printable prescription with registration number, diagnosis and signature line. |

## Google Calendar

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/api/integrations/google/authorize` | any signed-in user | Start connecting Google Calendar. |
| `GET` | `/api/integrations/google/callback` | Google redirect (state-checked) | OAuth redirect target for Google Calendar. |
| `POST` | `/api/integrations/google/disconnect` | any signed-in user | Disconnect Google Calendar. |
| `GET` | `/api/integrations/google/status` | any signed-in user | Whether Calendar is configured and connected. |

## Health probes

| Method | Path | Who can call it | What it does |
|---|---|---|---|
| `GET` | `/healthz` | public | Liveness probe. |
| `GET` | `/readyz` | public | Readiness probe: 503 only if the database is unreachable. |
