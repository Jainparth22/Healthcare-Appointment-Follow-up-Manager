"""Public one-tap pages reached from reminder messages (no login; signed token)."""
from __future__ import annotations

import html

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from ..database import get_db, utcnow
from ..models import MedicationReminder, Prescription
from ..services.quicklinks import read_ack_token

router = APIRouter(tags=["quick"], include_in_schema=False)

_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Medication</title><style>body{{font:16px/1.5 system-ui,sans-serif;max-width:420px;margin:12vh auto;padding:0 20px;text-align:center;color:#222}}
button{{font:inherit;padding:12px 28px;border:0;border-radius:10px;background:#173f3a;color:#fff;cursor:pointer}}</style></head>
<body>{body}</body></html>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(body=body), status_code=status)


def _describe(db: Session, rid: int) -> tuple[MedicationReminder, str] | None:
    r = db.get(MedicationReminder, rid)
    if r is None:
        return None
    p = db.get(Prescription, r.prescription_id)
    label = html.escape(p.medication_name + (f" {p.dosage}" if p and p.dosage else "")) if p else "your medicine"
    return r, label


@router.get("/r/{token}", response_class=HTMLResponse)
def ack_page(token: str, db: Session = Depends(get_db)):
    """GET only shows a confirmation button (link scanners must not change state)."""
    rid = read_ack_token(token)
    found = _describe(db, rid) if rid else None
    if not found:
        return _page("<h2>This link has expired</h2><p>Open the app to mark your dose as taken.</p>", 410)
    r, label = found
    if r.acknowledged_at is not None:
        return _page(f"<h2>Already recorded</h2><p>{label} is marked as taken. Thank you.</p>")
    return _page(
        f"<h2>Did you take {label}?</h2>"
        f'<form method="post" action="/r/{html.escape(token)}"><button type="submit">Yes, I took it</button></form>'
    )


@router.post("/r/{token}", response_class=HTMLResponse)
def ack_confirm(token: str, db: Session = Depends(get_db)):
    rid = read_ack_token(token)
    found = _describe(db, rid) if rid else None
    if not found:
        return _page("<h2>This link has expired</h2>", 410)
    r, label = found
    if r.acknowledged_at is None:
        r.acknowledged_at = utcnow()
        db.commit()
    return _page(f"<h2>Recorded</h2><p>{label} marked as taken. Stay well.</p>")
