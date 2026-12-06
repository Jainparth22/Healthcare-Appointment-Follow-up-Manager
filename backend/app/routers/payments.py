"""Payment endpoints: create an order for a held slot, verify the checkout, and
receive the provider's server-to-server webhook."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import ROLE_PATIENT, Payment, User
from ..security import require_role, verify_csrf_header
from ..services import payments

router = APIRouter(prefix="/api/payments", tags=["payments"])


class VerifyIn(BaseModel):
    order_id: str
    payment_id: str
    signature: str


@router.post("/appointments/{appointment_id}/order")
def create_order(
    appointment_id: int,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    return payments.create_order(db, patient.id, appointment_id)


@router.post("/verify")
def verify(
    payload: VerifyIn,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    p = payments.verify_checkout(db, patient.id, payload.order_id, payload.payment_id, payload.signature)
    return {"payment_id": p.id, "status": p.status, "appointment_id": p.appointment_id}


@router.post("/appointments/{appointment_id}/mock-pay")
def mock_pay(
    appointment_id: int,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    """Simulated checkout for the ``mock`` provider (dev/demo). Disabled for real providers."""
    from ..config import settings
    from ..errors import NotFound

    if settings.PAYMENT_PROVIDER != "mock":
        raise NotFound("Not available")
    order = payments.create_order(db, patient.id, appointment_id)
    pay_id = f"mock_pay_{order['payment_id']}"
    p = payments.verify_checkout(
        db, patient.id, order["order_id"], pay_id, payments.checkout_signature(order["order_id"], pay_id)
    )
    return {"payment_id": p.id, "status": p.status, "appointment_id": p.appointment_id}


@router.post("/webhook")
async def webhook(request: Request, db: Session = Depends(get_db)):
    """Provider -> us. Authenticated by HMAC signature, not by cookies/CSRF."""
    raw = await request.body()
    return payments.handle_webhook(db, raw, request.headers.get("X-Razorpay-Signature"))


@router.get("/mine")
def my_payments(patient: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Payment).where(Payment.patient_id == patient.id).order_by(Payment.id.desc())
    ).all()
    return [
        {"id": p.id, "appointment_id": p.appointment_id, "amount": p.amount, "currency": p.currency,
         "status": p.status, "created_at": p.created_at.isoformat()}
        for p in rows
    ]
