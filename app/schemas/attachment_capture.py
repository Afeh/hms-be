"""Phone capture-link request and response shapes."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from app.models.attachment_capture import AttachmentCaptureSession
    from app.models.patient import Patient
    from app.models.visit import Visit


class CaptureSessionResponse(BaseModel):
    """A freshly minted link. The token is returned once and never stored in clear."""

    model_config = ConfigDict(extra="ignore")

    id: str
    token: str
    visit_id: str
    expires_at: datetime
    uploads: int = 0

    @classmethod
    def from_model(
        cls, session: AttachmentCaptureSession, *, token: str
    ) -> CaptureSessionResponse:
        return cls(
            id=session.id or "",
            token=token,
            visit_id=session.visit_id,
            expires_at=session.expires_at,
            uploads=session.uploaded_count,
        )


class CaptureSessionStatusResponse(BaseModel):
    """What the phone needs to show: who, which visit, and how many images."""

    model_config = ConfigDict(extra="ignore")

    visit_id: str
    patient_name: str
    patient_number: str
    visit_type: str
    visit_date: datetime
    expires_at: datetime
    uploads: int
    visit_open: bool

    @classmethod
    def from_models(
        cls,
        session: AttachmentCaptureSession,
        visit: Visit,
        patient: Patient,
    ) -> CaptureSessionStatusResponse:
        return cls(
            visit_id=session.visit_id,
            patient_name=patient.display_name,
            patient_number=patient.patient_number,
            visit_type=visit.type,
            visit_date=visit.visit_date,
            expires_at=session.expires_at,
            uploads=session.uploaded_count,
            visit_open=visit.status == "open",
        )


__all__ = ["CaptureSessionResponse", "CaptureSessionStatusResponse"]
