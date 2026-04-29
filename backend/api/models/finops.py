from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, JSON, String
from sqlalchemy.dialects.postgresql import UUID

from backend.api.models.user import Base


class PowerSchedule(Base):
    __tablename__ = "power_schedules"

    id               = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id       = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    name             = Column(String(128), nullable=False)
    start_time       = Column(String(8),  nullable=True)   # "HH:MM"
    stop_time        = Column(String(8),  nullable=True)   # "HH:MM"
    days_of_week     = Column(JSON, nullable=False, default=lambda: [0, 1, 2, 3, 4])  # 0=Mon…6=Sun
    timezone         = Column(String(64), nullable=False, default="UTC")
    enabled          = Column(Boolean, nullable=False, default=True)
    resource_tag_key = Column(String(128), nullable=True)   # only target resources with this tag
    resource_tag_val = Column(String(128), nullable=True)
    created_at       = Column(DateTime(timezone=True), nullable=False,
                              default=lambda: datetime.now(timezone.utc))


class AlertType(str, enum.Enum):
    EMAIL   = "email"
    WEBHOOK = "webhook"


class AlertDestination(Base):
    __tablename__ = "alert_destinations"

    id          = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id  = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    type        = Column(Enum(AlertType), nullable=False)
    destination = Column(String(512), nullable=False)   # email address or webhook URL
    events      = Column(JSON, nullable=False,
                         default=lambda: ["budget_exceeded", "anomaly_detected", "orphan_found"])
    enabled     = Column(Boolean, nullable=False, default=True)
    created_at  = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc))
