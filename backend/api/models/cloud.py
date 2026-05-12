from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum, Float,
    ForeignKey, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID

from backend.api.models.user import Base


class CloudType(str, enum.Enum):
    AWS        = "aws"
    AZURE      = "azure"
    GCP        = "gcp"
    KUBERNETES = "kubernetes"


class CloudAccountStatus(str, enum.Enum):
    PENDING = "pending"
    ACTIVE  = "active"
    INVALID = "invalid"


class CloudAccount(Base):
    __tablename__ = "cloud_accounts"
    __table_args__ = (
        # A cloud account belongs to either an org or a user, never neither.
        CheckConstraint(
            "org_id IS NOT NULL OR user_id IS NOT NULL",
            name="chk_cloud_account_has_owner",
        ),
        # Prevent duplicate credential refs within the same org or user scope.
        UniqueConstraint("org_id", "credentials_ref", name="uq_org_cred_ref"),
        UniqueConstraint("user_id", "credentials_ref", name="uq_user_cred_ref"),
    )

    id         = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # Exactly one of these is set: org-scoped OR personal.
    org_id     = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True)
    user_id    = Column(UUID(as_uuid=True), ForeignKey("users.id",         ondelete="CASCADE"), nullable=True, index=True)

    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)

    alias       = Column(String(128), nullable=False)
    cloud_type  = Column(Enum(CloudType), nullable=False)

    # Key Vault secret name in the owner's vault — value is a JSON blob of credentials.
    # The secret value never leaves Key Vault.
    credentials_ref = Column(String(256), nullable=False)

    # Cloud-side canonical identifier: AWS account ID / Azure subscription ID / GCP project ID.
    account_id  = Column(String(256), nullable=True)

    status               = Column(Enum(CloudAccountStatus), nullable=False, default=CloudAccountStatus.PENDING)
    error_message        = Column(Text, nullable=True)
    monthly_budget_usd   = Column(Float, nullable=True)
    daily_budget_usd     = Column(Float, nullable=True)
    alert_threshold_pct  = Column(Float, nullable=True)   # fire alert when projected >= X% of monthly budget
    last_report_cost_usd = Column(Float, nullable=True)   # cached from last report generation
    last_report_period   = Column(String(32), nullable=True)  # e.g. "2024-01-01/2024-01-31"

    last_validated_at = Column(DateTime(timezone=True), nullable=True)
    last_synced_at    = Column(DateTime(timezone=True), nullable=True)
    created_at        = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    def __repr__(self):
        owner = f"org={self.org_id}" if self.org_id else f"user={self.user_id}"
        return f"<CloudAccount {self.cloud_type}:{self.alias} {owner} status={self.status}>"
