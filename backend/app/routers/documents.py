"""Patient documents (lab reports, photos). Stored on disk under random keys;
access is limited to the owner and to doctors who actually treat that patient."""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..errors import BadRequest, Forbidden, NotFound
from ..models import (
    APPT_COMPLETED,
    APPT_CONFIRMED,
    ROLE_DOCTOR,
    ROLE_PATIENT,
    Appointment,
    PatientDocument,
    User,
)
from ..security import get_current_user, require_role, verify_csrf_header
from ..services import events

router = APIRouter(prefix="/api/documents", tags=["documents"])

# Content type is decided by the file's magic bytes, never by what the client claims.
_MAGIC = {
    b"%PDF-": "application/pdf",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
}


def _sniff(head: bytes) -> str | None:
    for magic, ctype in _MAGIC.items():
        if head.startswith(magic):
            return ctype
    return None


def _root() -> Path:
    p = Path(settings.UPLOAD_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_name(name: str) -> str:
    base = os.path.basename(name or "document").replace("\x00", "")
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .") or "document"
    return base[:120]


def _body(d: PatientDocument) -> dict:
    return {"id": d.id, "filename": d.filename, "content_type": d.content_type,
            "size_bytes": d.size_bytes, "appointment_id": d.appointment_id,
            "created_at": d.created_at.isoformat()}


@router.post("", status_code=201)
async def upload(
    request: Request,
    file: UploadFile = File(...),
    appointment_id: int | None = Form(default=None),
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise BadRequest(f"File is larger than {settings.MAX_UPLOAD_MB} MB")
    if not data:
        raise BadRequest("The file is empty")
    ctype = _sniff(data[:16])
    if ctype is None:
        raise BadRequest("Only PDF, PNG or JPEG files are accepted")
    if appointment_id is not None:
        appt = db.get(Appointment, appointment_id)
        if appt is None or appt.patient_id != patient.id:
            raise Forbidden("Not your appointment")
    count = len(db.scalars(select(PatientDocument.id).where(PatientDocument.patient_id == patient.id)).all())
    if count >= 50:
        raise BadRequest("Document limit reached; delete some first")

    key = uuid.uuid4().hex
    (_root() / key).write_bytes(data)
    doc = PatientDocument(
        patient_id=patient.id, appointment_id=appointment_id, filename=_safe_name(file.filename or ""),
        content_type=ctype, size_bytes=len(data), storage_key=key,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return _body(doc)


@router.get("")
def list_documents(patient: User = Depends(require_role(ROLE_PATIENT)), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(PatientDocument).where(PatientDocument.patient_id == patient.id).order_by(PatientDocument.id.desc())
    ).all()
    return [_body(d) for d in rows]


def _doctor_treats(db: Session, doctor: User, patient_id: int) -> bool:
    if doctor.doctor_profile is None:
        return False
    return db.scalar(
        select(Appointment.id).where(
            Appointment.doctor_id == doctor.doctor_profile.id,
            Appointment.patient_id == patient_id,
            Appointment.status.in_((APPT_CONFIRMED, APPT_COMPLETED)),
        )
    ) is not None


@router.get("/{doc_id}/download")
def download(
    doc_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc = db.get(PatientDocument, doc_id)
    if doc is None:
        raise NotFound("Document not found")
    allowed = (user.role == ROLE_PATIENT and doc.patient_id == user.id) or (
        user.role == ROLE_DOCTOR and _doctor_treats(db, user, doc.patient_id)
    )
    if not allowed:
        raise Forbidden("Not allowed to view this document")
    path = _root() / doc.storage_key
    if not path.exists():
        raise NotFound("File is missing")
    if user.id != doc.patient_id:
        events.audit(db, actor=user, action="download_document", resource="document", resource_id=doc.id,
                     patient_id=doc.patient_id, ip=request.client.host if request.client else None)
        db.commit()
    return FileResponse(
        path, media_type=doc.content_type, filename=doc.filename,
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
    )


@router.delete("/{doc_id}", status_code=204)
def delete_document(
    doc_id: int,
    _csrf: None = Depends(verify_csrf_header),
    patient: User = Depends(require_role(ROLE_PATIENT)),
    db: Session = Depends(get_db),
):
    doc = db.get(PatientDocument, doc_id)
    if doc is None:
        raise NotFound("Document not found")
    if doc.patient_id != patient.id:
        raise Forbidden("Not your document")
    try:
        (_root() / doc.storage_key).unlink(missing_ok=True)
    finally:
        db.delete(doc)
        db.commit()
