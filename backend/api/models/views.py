from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, JSON, String
from sqlalchemy.dialects.postgresql import UUID

from backend.api.models.user import Base


class SavedView(Base):
    __tablename__ = "saved_views"

    id          = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id     = Column(UUID(as_uuid=True), nullable=True, index=True)
    org_id      = Column(UUID(as_uuid=True), nullable=True, index=True)
    name        = Column(String(128), nullable=False)
    description = Column(String(512), nullable=True)
    # List of {field, operator, value} dicts — applied client-side
    filters     = Column(JSON, nullable=False, default=list)
    created_at  = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc))


class ResourceCountAlert(Base):
    """Alert when the number of resources in a pool (or globally) exceeds a threshold."""
    __tablename__ = "resource_count_alerts"

    id            = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id       = Column(UUID(as_uuid=True), nullable=True, index=True)
    org_id        = Column(UUID(as_uuid=True), nullable=True, index=True)
    name          = Column(String(128), nullable=False)
    # Scope filters (None = any)
    resource_type = Column(String(64), nullable=True)
    cloud_type    = Column(String(32), nullable=True)
    pool_id       = Column(UUID(as_uuid=True), nullable=True)   # restrict to one pool
    # Threshold
    threshold     = Column(Integer, nullable=False)
    operator      = Column(String(4), nullable=False, default="gt")  # gt | lt | gte | lte
    # Notification target
    destination   = Column(String(512), nullable=False)
    dest_type     = Column(String(16), nullable=False, default="email")  # email | webhook
    enabled       = Column(Boolean, nullable=False, default=True)
    # State
    last_count    = Column(Integer, nullable=True)
    last_checked  = Column(DateTime(timezone=True), nullable=True)
    last_fired    = Column(DateTime(timezone=True), nullable=True)
    created_at    = Column(DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))
