"""MongoDB document models, subclassing `app.db.tenancy.TenantDocument`.

Response bodies belong in `app.schemas`; these are the stored shapes.
"""

from app.models.attachment_capture import AttachmentCaptureSession
from app.models.counter import Counter
from app.models.identity import Identity, MfaState, PersonName
from app.models.outbox import OutboxEvent
from app.models.patient import (
    NextOfKin,
    Patient,
    PatientAddress,
    PatientName,
    Payer,
)
from app.models.refresh_token import RefreshToken
from app.models.role import Role
from app.models.session import Session
from app.models.tenant import Tenant
from app.models.tenant_config import TenantConfig
from app.models.user import ProfessionalProfile, User
from app.models.visit import Visit
from app.models.visit_attachment import AttachmentStatus, VisitAttachment
from app.models.vital_signs import VitalSigns, VitalWarning

__all__ = [
    "AttachmentCaptureSession",
    "AttachmentStatus",
    "Counter",
    "Identity",
    "MfaState",
    "NextOfKin",
    "OutboxEvent",
    "Patient",
    "PatientAddress",
    "PatientName",
    "Payer",
    "PersonName",
    "ProfessionalProfile",
    "RefreshToken",
    "Role",
    "Session",
    "Tenant",
    "TenantConfig",
    "User",
    "Visit",
    "VisitAttachment",
    "VitalSigns",
    "VitalWarning",
]
