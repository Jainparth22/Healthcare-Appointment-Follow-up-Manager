"""Generate docs/api-reference.md from the running application.

    cd backend && PYTHONPATH=. python -m tools.gen_api_docs          # rewrite the file
    cd backend && PYTHONPATH=. python -m tools.gen_api_docs --check  # exit 1 if it is stale

"Who can call it" is *measured*, not written by hand: every endpoint is called
anonymously and as a patient, doctor, admin and front-desk user, and a role counts
as allowed unless the server answers 401/403. The test-suite runs ``render()`` and
fails if the committed file differs, so the reference cannot drift from the code.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile

ROLES = ("patient", "doctor", "admin", "staff")
# Endpoints that would end the probe's own sessions / are public by design / need real secrets.
SKIP_PROBE: dict[tuple[str, str], str] = {
    ("POST", "/api/auth/register"): "public",
    ("POST", "/api/auth/login"): "public",
    ("POST", "/api/auth/logout"): "public",
    ("POST", "/api/auth/forgot"): "public",
    ("POST", "/api/auth/reset"): "public (signed reset token)",
    ("POST", "/api/auth/logout-all"): "any signed-in user",
    ("POST", "/api/auth/change-password"): "any signed-in user",
    ("POST", "/api/payments/webhook"): "payment provider (HMAC signature)",
    ("GET", "/api/integrations/google/callback"): "Google redirect (state-checked)",
    ("PATCH", "/api/admin/users/{user_id}/active"): "admin",
    ("GET", "/metrics"): "metrics token (404 unless METRICS_TOKEN is set)",
    ("POST", "/api/profile/delete-account"): "patient",
}
PURPOSE: dict[tuple[str, str], str] = {
    ("GET", "/api/admin/analytics"): "Clinic KPIs for a period: bookings, no-show and cancellation rates, utilisation, AI fallback rate, follow-up conversion, revenue, top diagnoses.",
    ("GET", "/api/admin/appointments"): "List appointments (optionally by status) with patient and doctor names.",
    ("GET", "/api/admin/audit"): "Browse the audit log (who viewed or changed which record), newest first.",
    ("GET", "/api/admin/doctors"): "List all doctor profiles.",
    ("POST", "/api/admin/doctors"): "Create a doctor account + profile (registration number, fee, video visits, working hours).",
    ("GET", "/api/admin/doctors/{doctor_id}"): "One doctor with working hours and leave days.",
    ("PATCH", "/api/admin/doctors/{doctor_id}"): "Edit a doctor (specialisation, slot length, fee, registration number, active).",
    ("GET", "/api/admin/doctors/{doctor_id}/blocks"): "List a doctor's partial-day absences.",
    ("DELETE", "/api/admin/doctors/{doctor_id}/blocks/{block_id}"): "Remove a partial-day absence and reopen its slots (the waitlist is offered them).",
    ("POST", "/api/admin/doctors/{doctor_id}/leave"): "Mark a whole day of leave: cancels that day's bookings, refunds, emails patients with alternative slots.",
    ("DELETE", "/api/admin/doctors/{doctor_id}/leave/{leave_date}"): "Cancel a leave day and reopen its slots.",
    ("PUT", "/api/admin/doctors/{doctor_id}/working-hours"): "Replace weekly working hours (future free slots are rebuilt atomically).",
    ("GET", "/api/admin/outbox"): "Message delivery view / dead-letter queue.",
    ("GET", "/api/admin/patients"): "List patients (the read is audited).",
    ("POST", "/api/admin/reference/drugs"): "Add or update one drug (classes, brands, ATC code, daily maximum).",
    ("POST", "/api/admin/reference/import-drugs"): "Bulk-import drugs from a CSV (max 5 MB).",
    ("POST", "/api/admin/reference/import-icd"): "Bulk-import ICD-10 codes from a CSV (max 5 MB).",
    ("POST", "/api/admin/reference/interactions"): "Add or update a drug-interaction rule (moderate / major / contraindicated).",
    ("POST", "/api/admin/reference/seed"): "Insert any missing starter drugs, rules and ICD codes (never overwrites edits).",
    ("GET", "/api/admin/reference/summary"): "How much reference data is loaded, by source.",
    ("GET", "/api/admin/settings"): "All editable clinic settings with current value, default and bounds.",
    ("DELETE", "/api/admin/settings/{key}"): "Reset one setting to its environment default.",
    ("GET", "/api/admin/stats"): "Dashboard totals and recent appointments.",
    ("POST", "/api/appointments/hold"): "Reserve a free slot for the patient (or a family member) for the hold time.",
    ("POST", "/api/appointments/{appointment_id}/cancel"): "Cancel an appointment; late cancellations are flagged and not refunded.",
    ("POST", "/api/appointments/{appointment_id}/confirm"): "Confirm a held slot (402 if a fee is required and unpaid).",
    ("POST", "/api/appointments/{appointment_id}/reschedule"): "Move to another slot with the same doctor.",
    ("GET", "/api/appointments/{appointment_id}/timeline"): "Ordered event history of an appointment (patient, treating doctor, admin or staff).",
    ("POST", "/api/auth/change-password"): "Change password (needs the current one); signs out other devices.",
    ("POST", "/api/auth/login"): "Sign in; sets the session cookie and returns a bearer token. Five failures lock the account for 15 minutes.",
    ("POST", "/api/auth/logout"): "Clear this browser's session cookies.",
    ("GET", "/api/auth/me"): "The signed-in user.",
    ("POST", "/api/auth/register"): "Create a patient account (other roles are created by an admin).",
    ("POST", "/api/auth/reset"): "Set a new password using a single-use reset token; signs out every device.",
    ("GET", "/api/doctor/followups"): "The doctor's pending follow-ups (patients who have not booked yet).",
    ("GET", "/api/doctors"): "Search active doctors (optionally by specialisation).",
    ("GET", "/api/doctors/{doctor_id}"): "A doctor's profile and working hours.",
    ("GET", "/api/doctors/{doctor_id}/slots"): "Free slots for a date (clinic time zone).",
    ("GET", "/api/documents"): "The patient's uploaded documents.",
    ("POST", "/api/documents"): "Upload a PDF/PNG/JPEG (type checked by content, max 5 MB).",
    ("DELETE", "/api/documents/{doc_id}"): "Delete one of your documents (file and record).",
    ("GET", "/api/documents/{doc_id}/download"): "Download a document (owner, or a doctor treating the patient; audited).",
    ("GET", "/api/followups"): "The patient's follow-ups with due dates and status.",
    ("GET", "/api/integrations/google/authorize"): "Start connecting Google Calendar.",
    ("GET", "/api/integrations/google/callback"): "OAuth redirect target for Google Calendar.",
    ("POST", "/api/integrations/google/disconnect"): "Disconnect Google Calendar.",
    ("GET", "/api/integrations/google/status"): "Whether Calendar is configured and connected.",
    ("POST", "/api/payments/appointments/{appointment_id}/order"): "Create (or reuse) the payment order for a held appointment.",
    ("GET", "/api/payments/mine"): "The patient's payments.",
    ("POST", "/api/payments/verify"): "Verify a completed checkout (server-side HMAC signature).",
    ("GET", "/api/profile"): "The patient's health profile, privacy choices and reminder preferences.",
    ("PUT", "/api/profile"): "Update profile, AI consent, history sharing, language, reminder channel and daily dose times.",
    ("GET", "/api/profile/dependents"): "Family members the patient books for.",
    ("POST", "/api/profile/dependents"): "Add a family member (max 10).",
    ("DELETE", "/api/profile/dependents/{dependent_id}"): "Remove a family member.",
    ("GET", "/api/reference/drugs"): "Autocomplete over drug generics and brands (needs 2+ characters).",
    ("GET", "/api/reference/icd"): "Search ICD-10 by code prefix or title.",
    ("POST", "/api/reminders/{reminder_id}/ack"): "Mark a medicine dose as taken.",
    ("POST", "/api/staff/appointments/{appointment_id}/check-in"): "Check a patient in (owning doctor, admin or staff).",
    ("POST", "/api/staff/appointments/{appointment_id}/no-show"): "Mark a no-show after the grace period; emails the patient.",
    ("GET", "/api/visits/appointments/{appointment_id}/previsit"): "The AI pre-visit summary for an appointment.",
    ("GET", "/api/visits/appointments/{appointment_id}/vitals"): "Vitals recorded for an appointment.",
    ("POST", "/api/visits/appointments/{appointment_id}/vitals"): "Record vitals (validated; critical values email the doctor).",
    ("GET", "/api/visits/schedule"): "The doctor's holding/confirmed visits with urgency, red flags and vitals status.",
    ("GET", "/api/waitlist"): "The patient's active waitlist entries.",
    ("POST", "/api/waitlist"): "Join a doctor's waitlist for a date range.",
    ("DELETE", "/api/waitlist/{entry_id}"): "Leave a waitlist.",
    ("GET", "/healthz"): "Liveness probe.",
    ("GET", "/print/invoice/{payment_id}"): "Printable invoice (GST split if configured; credit note if refunded).",
    ("GET", "/print/prescription/{appointment_id}"): "Printable prescription with registration number, diagnosis and signature line.",
    ("GET", "/readyz"): "Readiness probe: 503 only if the database is unreachable.",
}

TAG_TITLES = {
    "auth": "Authentication", "doctors": "Doctors & availability", "appointments": "Patient: appointments",
    "visits": "Doctor: visits", "profile": "Patient: profile, family, data rights", "workflow": "Workflow: follow-ups, waitlist, front desk, reminders",
    "ai": "AI helpers", "clinical": "Clinical reference & vitals", "reference-admin": "Admin: drug & ICD reference data",
    "admin": "Admin: doctors, leave, stats", "admin-ops": "Admin: staff, audit, analytics, absences",
    "admin-settings": "Admin: clinic settings", "payments": "Payments", "documents": "Documents",
    "printables": "Printable pages & metrics", "integrations": "Google Calendar", "health": "Health probes",
}
TAG_ORDER = list(TAG_TITLES)


def _first_sentence(text: str | None) -> str:
    if not text:
        return ""
    line = " ".join(text.strip().split("\n\n")[0].split())
    m = re.match(r"(.+?[.!?])(\s|$)", line)
    return (m.group(1) if m else line).replace("|", "\\|")


def _roles_cell(anon_denied: bool, allowed: list[str], override: str | None) -> str:
    if override:
        return override
    if not anon_denied:
        return "public"
    if len(allowed) == len(ROLES):
        return "any signed-in user"
    return ", ".join(allowed) if allowed else "(none)"


def render(client, make_user) -> str:
    """``make_user(role) -> auth headers``. ``client`` is a FastAPI TestClient."""
    import re as _re

    headers = {r: make_user(r) for r in ROLES}
    spec = client.app.openapi()
    rows: dict[str, list[tuple[str, str, str, str]]] = {}
    for path, ops in sorted(spec["paths"].items()):
        for method, op in sorted(ops.items()):
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            m = method.upper()
            url = _re.sub(r"\{[^}]+\}", "1", path)
            override = SKIP_PROBE.get((m, path))
            if override:
                cell = override
            else:
                anon = client.request(m, url, json={} if m != "GET" else None).status_code
                allowed = [r for r in ROLES
                           if client.request(m, url, headers=headers[r], json={} if m != "GET" else None).status_code not in (401, 403)]
                cell = _roles_cell(anon in (401, 403), allowed, None)
            tag = (op.get("tags") or ["other"])[0]
            purpose = PURPOSE.get((m, path)) or _first_sentence(op.get("description")) or op.get("summary", "").replace("|", "\\|")
            rows.setdefault(tag, []).append((m, path, cell, purpose))

    out = [
        "# API reference",
        "",
        "> **Generated** by `backend/tools/gen_api_docs.py` from the running application — do not edit by hand.",
        "> A test fails if this file is out of date. Interactive version: `/docs` (Swagger) on a running server.",
        "",
        f"**{sum(len(v) for v in rows.values())} endpoints.** \"Who can call it\" is measured by calling every endpoint as each role.",
        "",
        "## How to call the API",
        "",
        "| Topic | Rule |",
        "|---|---|",
        "| Authentication | `Authorization: Bearer <jwt>` (get one from `POST /api/auth/login`), or the httpOnly session cookie the website uses. |",
        "| CSRF | Cookie-authenticated writes must send the `X-CSRF-Token` header (value of the `hcv_csrf` cookie). Bearer requests are exempt. |",
        "| Idempotency | `hold`, `confirm`, `cancel`, `reschedule`, `complete` and leave accept an `Idempotency-Key` header; a retry replays the first result. |",
        "| Errors | JSON `{\"detail\": \"...\"}`. `401` not signed in / revoked · `402` payment required · `403` role or ownership · `404` not found · `409` conflict (slot taken, state changed, safety warning) · `422` invalid input. |",
        "| Roles | `patient`, `doctor`, `admin`, `staff` (front desk). Ownership is also enforced inside handlers (a doctor cannot open another doctor's visit; a patient cannot read someone else's document). |",
        "| Rate limits | Login, register, forgot-password, booking and AI endpoints are rate-limited (Redis token bucket; fails open if Redis is down). |",
        "",
    ]
    for tag in TAG_ORDER + sorted(set(rows) - set(TAG_ORDER)):
        if tag not in rows:
            continue
        out += [f"## {TAG_TITLES.get(tag, tag.title())}", "", "| Method | Path | Who can call it | What it does |", "|---|---|---|---|"]
        for m, path, cell, purpose in sorted(rows[tag], key=lambda r: (r[1], r[0])):
            out.append(f"| `{m}` | `{path}` | {cell} | {purpose} |")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _standalone() -> int:
    tmp = tempfile.mkdtemp(prefix="hcv-docs-")
    os.environ.update(
        DATABASE_URL=f"sqlite:///{pathlib.Path(tmp, 'd.db').as_posix()}", RATE_LIMIT_ENABLED="false",
        REDIS_URL="redis://127.0.0.1:6399/15", CELERY_TASK_ALWAYS_EAGER="true", SECRET_KEY="docs-" + "k" * 40,
        GEMINI_API_KEY="", ANTHROPIC_API_KEY="", LOG_LEVEL="CRITICAL",
    )
    import logging

    logging.disable(logging.CRITICAL)
    from fastapi.testclient import TestClient

    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import DoctorProfile
    from app.security import create_access_token
    from app.services.accounts import register_user

    Base.metadata.create_all(engine)
    with TestClient(app) as client, SessionLocal() as db:
        def make_user(role: str) -> dict:
            u = register_user(db, email=f"{role}@docs.test", password="password123", full_name=role, role=role)
            if role == "doctor":
                db.add(DoctorProfile(user_id=u.id, specialisation="General")); db.commit(); db.refresh(u)
            return {"Authorization": "Bearer " + create_access_token(u)}

        text = render(client, make_user)
    target = pathlib.Path(__file__).resolve().parents[2] / "docs" / "api-reference.md"
    if "--check" in sys.argv:
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        if current != text:
            print("docs/api-reference.md is stale: run `PYTHONPATH=. python -m tools.gen_api_docs`")
            return 1
        print("docs/api-reference.md is up to date")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target} ({text.count(chr(10))} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(_standalone())
