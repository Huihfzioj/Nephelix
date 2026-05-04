from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID

from backend.api.models.user import Base


class ShareableResource(Base):
    __tablename__ = "shareable_resources"

    id               = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cloud_account_id = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    resource_id      = Column(String(512), nullable=False)
    resource_type    = Column(String(64), nullable=False)
    name             = Column(String(256), nullable=False)
    description      = Column(Text, nullable=True)
    created_at       = Column(DateTime(timezone=True), nullable=False,
                              default=lambda: datetime.now(timezone.utc))


class ResourceBooking(Base):
    __tablename__ = "resource_bookings"

    id                    = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    shareable_resource_id = Column(UUID(as_uuid=True),
                                   ForeignKey("shareable_resources.id", ondelete="CASCADE"),
                                   nullable=False, index=True)
    booked_by_user_id     = Column(UUID(as_uuid=True), nullable=False)
    title                 = Column(String(256), nullable=False)
    notes                 = Column(Text, nullable=True)
    start_time            = Column(DateTime(timezone=True), nullable=False)
    end_time              = Column(DateTime(timezone=True), nullable=False)
    # "active" | "cancelled"
    status                = Column(String(16), nullable=False, default="active")
    created_at            = Column(DateTime(timezone=True), nullable=False,
                                   default=lambda: datetime.now(timezone.utc))
