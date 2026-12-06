"""Print-ready prescription (HTML with print CSS -> "Save as PDF" in any browser;
no PDF library needed) and the Prometheus-style /metrics endpoint."""
from __future__ import annotations

import html
import json
from collections import Counter

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..errors import Forbidden, NotFound
from ..models import (
    ROLE_DOCTOR,
    ROLE_PATIENT,
    SUMMARY_POSTVISIT,
    Appointment,
    EmailOutbox,
    FollowUp,
    Prescription,
    Summary,
    User,
)
from ..security import get_current_user
from ..services.llm import base
from ..services.llm.service import latest_summary

router = APIRouter(tags=["printables"])

_E = html.escape


@router.get("/print/prescription/{appointment_id}", response_class=HTMLResponse)
def print_prescription(
    appointment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    appt = db.get(Appointment, appointment_id)
    if appt is None:
        raise NotFound("Appointment not found")
    is_patient = user.role == ROLE_PATIENT and appt.patient_id == user.id
    is_doctor = user.role == ROLE_DOCTOR and user.doctor_profile and user.doctor_profile.id == appt.doctor_id
    if not (is_patient or is_doctor):
        raise Forbidden("Not allowed to view this prescription")
    sm = latest_summary(db, appt.id, SUMMARY_POSTVISIT)
    if is_patient and not (sm is not None and sm.approval_status == "approved"):
        raise Forbidden("Your doctor has not released this visit's summary yet")

    rx = db.scalars(select(Prescription).where(Prescription.appointment_id == appt.id)).all()
    follow = []
    if sm is not None and sm.data_json:
        follow = json.loads(sm.data_json).get("follow_up_steps", [])
    when = appt.scheduled_start.strftime("%d %b %Y") if appt.scheduled_start else ""
    reg_no = appt.doctor.registration_no
    reg_line = (
        f"Reg. No. {_E(reg_no)}" if reg_no
        else '<strong style="color:#9b2f1f">Registration number not on file - not valid as a prescription until added.</strong>'
    )
    sign_line = "Digitally issued via the clinic system." if reg_no else ""
    rows = "".join(
        f"<tr><td>{_E(p.medication_name)}</td><td>{_E(p.dosage or '')}</td><td>{_E(p.frequency or '')}</td>"
        f"<td>{p.duration_days} day(s)</td><td>{_E(p.instructions or '')}</td></tr>"
        for p in rx
    ) or '<tr><td colspan="5">No medicines prescribed.</td></tr>'
    steps = "".join(f"<li>{_E(s)}</li>" for s in follow)
    from ..services import coding as _coding

    dx = _coding.for_appointment(db, appt.id)
    dx_line = ("<p><strong>Diagnosis:</strong> " + "; ".join(f"{_E(d['title'])} ({_E(d['code'])})" for d in dx) + "</p>") if dx else ""
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>Prescription #{appt.id}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:760px;margin:32px auto;color:#111}}
h1{{font-size:20px;margin:0}}table{{width:100%;border-collapse:collapse;margin:16px 0}}
th,td{{border:1px solid #ccc;padding:6px 8px;text-align:left}}th{{background:#f3f3f3}}
.muted{{color:#555}}.bar{{border-bottom:2px solid #111;padding-bottom:8px;margin-bottom:16px}}
@media print{{.noprint{{display:none}}}}</style></head><body>
<div class="bar"><h1>{_E(settings.EMAIL_FROM_NAME)}</h1>
<div class="muted">Dr. {_E(appt.doctor.user.full_name)}{(", " + _E(appt.doctor.qualifications)) if appt.doctor.qualifications else ""}
&middot; {_E(appt.doctor.specialisation)}<br>{reg_line}</div></div>
<p><strong>Patient:</strong> {_E(appt.patient.full_name)} &nbsp; <strong>Date:</strong> {_E(when)}
&nbsp; <strong>Ref:</strong> #{appt.id}</p>
{dx_line}<table><tr><th>Medicine</th><th>Dose</th><th>Frequency</th><th>Duration</th><th>Instructions</th></tr>{rows}</table>
{('<h3>Follow-up</h3><ul>' + steps + '</ul>') if steps else ''}
<p style="margin-top:36px">______________________<br>Dr. {_E(appt.doctor.user.full_name)} {_E(sign_line)}</p>
<p class="muted">This prescription was issued by the doctor named above. Medicines and doses are as entered by
the doctor; any summary text was AI-assisted and reviewed by the doctor.</p>
<p class="noprint"><button onclick="window.print()">Print / Save as PDF</button></p></body></html>"""
    return HTMLResponse(page)


@router.get("/print/invoice/{payment_id}", response_class=HTMLResponse)
def print_invoice(payment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from ..models import PAY_PAID, PAY_REFUNDED, ROLE_ADMIN, ROLE_STAFF, Payment

    pay = db.get(Payment, payment_id)
    if pay is None:
        raise NotFound("Payment not found")
    if not ((user.role == ROLE_PATIENT and pay.patient_id == user.id) or user.role in (ROLE_ADMIN, ROLE_STAFF)):
        raise Forbidden("Not allowed to view this invoice")
    if pay.status not in (PAY_PAID, PAY_REFUNDED):
        raise NotFound("No invoice for an unpaid order")
    appt = db.get(Appointment, pay.appointment_id)
    rate = settings.GST_RATE_PERCENT
    gross = pay.amount / 100
    base = gross / (1 + rate / 100) if rate else gross
    tax = gross - base
    inv_no = f"INV-{pay.created_at.year}-{pay.id:06d}"
    gst_note = f"GST @ {rate:g}% included" if rate else "Exempt: healthcare services by a clinical establishment"
    credit = (f'<p><strong>Refunded.</strong> A credit note for ₹{gross:,.2f} applies to this invoice.</p>'
              if pay.status == PAY_REFUNDED else "")
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>{inv_no}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:700px;margin:32px auto;color:#111}}
table{{width:100%;border-collapse:collapse;margin:16px 0}}th,td{{border:1px solid #ccc;padding:6px 8px;text-align:left}}
.r{{text-align:right}}@media print{{.noprint{{display:none}}}}</style></head><body>
<h1>{_E(settings.EMAIL_FROM_NAME)}</h1><div>{_E(settings.CLINIC_ADDRESS)}</div>
<div>{('GSTIN: ' + _E(settings.CLINIC_GSTIN)) if settings.CLINIC_GSTIN else ''}</div>
<h2>Invoice {inv_no}</h2><p>Date: {pay.created_at.strftime('%d %b %Y')} &nbsp; Patient: {_E(appt.patient.full_name)}</p>
<table><tr><th>Description</th><th class="r">Amount (₹)</th></tr>
<tr><td>Consultation - Dr. {_E(appt.doctor.user.full_name)} ({_E(appt.doctor.specialisation)})</td><td class="r">{base:,.2f}</td></tr>
{('<tr><td>GST</td><td class="r">' + format(tax, ",.2f") + '</td></tr>') if rate else ''}
<tr><th>Total</th><th class="r">{gross:,.2f}</th></tr></table>
<p>{_E(gst_note)}. Paid via {_E(pay.provider)}.</p>{credit}
<p class="noprint"><button onclick="window.print()">Print / Save as PDF</button></p></body></html>"""
    return HTMLResponse(page)


@router.get("/metrics", response_class=PlainTextResponse)
def metrics(request: Request, db: Session = Depends(get_db)):
    """Prometheus text format. Disabled unless METRICS_TOKEN is set (then Bearer-protected)."""
    token = settings.METRICS_TOKEN
    if not token:
        raise NotFound("metrics are disabled")
    import hmac

    given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(given, token):
        raise Forbidden("bad metrics token")

    lines: list[str] = []

    def gauge(name: str, help_: str, samples: dict[str, float] | float, label: str | None = None) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} gauge")
        if isinstance(samples, dict):
            for k, v in samples.items():
                lines.append(f'{name}{{{label}="{k}"}} {v}')
        else:
            lines.append(f"{name} {samples}")

    gauge("hcv_appointments", "Appointments by status",
          dict(db.execute(select(Appointment.status, func.count(Appointment.id)).group_by(Appointment.status)).all()),
          "status")
    gauge("hcv_outbox", "Outbox messages by status",
          dict(db.execute(select(EmailOutbox.status, func.count(EmailOutbox.id)).group_by(EmailOutbox.status)).all()),
          "status")
    gauge("hcv_followups", "Follow-ups by status",
          dict(db.execute(select(FollowUp.status, func.count(FollowUp.id)).group_by(FollowUp.status)).all()),
          "status")
    sums = Counter(s.status for s in db.scalars(select(Summary)).all())
    gauge("hcv_ai_summaries", "AI summaries by outcome", dict(sums), "status")
    gauge("hcv_ai_pending_approval", "Post-visit drafts awaiting a doctor",
          db.scalar(select(func.count(Summary.id)).where(Summary.approval_status == "pending")) or 0)
    gauge("hcv_llm_circuit_open", "1 when the LLM circuit breaker is open", 0 if base.breaker.allow() else 1)
    return PlainTextResponse("\n".join(lines) + "\n")
