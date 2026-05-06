from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, JSON, String
from sqlalchemy.dialects.postgresql import UUID

from backend.api.models.user import Base


class Pool(Base):
    __tablename__ = "pools"

    id                 = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name               = Column(String(128), nullable=False)
    description        = Column(String(512), nullable=True)
    user_id            = Column(UUID(as_uuid=True), nullable=True, index=True)
    org_id             = Column(UUID(as_uuid=True), nullable=True, index=True)
    parent_id          = Column(UUID(as_uuid=True), ForeignKey("pools.id", ondelete="SET NULL"),
                                nullable=True)
    monthly_budget_usd = Column(Float, nullable=True)
    daily_budget_usd   = Column(Float, nullable=True)
    total_budget_usd   = Column(Float, nullable=True)
    color              = Column(String(16), nullable=True, default="#6366f1")
    created_at         = Column(DateTime(timezone=True), nullable=False,
                                default=lambda: datetime.now(timezone.utc))


class PoolAssignmentRule(Base):
    __tablename__ = "pool_assignment_rules"

    id           = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pool_id      = Column(UUID(as_uuid=True), ForeignKey("pools.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    # "tag" | "account" | "cloud_type" | "name_pattern"
    rule_type    = Column(String(32), nullable=False)
    tag_key      = Column(String(128), nullable=True)
    tag_value    = Column(String(128), nullable=True)
    account_id   = Column(UUID(as_uuid=True), nullable=True)
    cloud_type   = Column(String(32), nullable=True)
    name_pattern = Column(String(256), nullable=True)
    priority     = Column(Integer, nullable=False, default=100)
    created_at   = Column(DateTime(timezone=True), nullable=False,
                          default=lambda: datetime.now(timezone.utc))


class ResourcePoolAssignment(Base):
    __tablename__ = "resource_pool_assignments"

    id               = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pool_id          = Column(UUID(as_uuid=True), ForeignKey("pools.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    cloud_account_id = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                              nullable=False)
    resource_id      = Column(String(512), nullable=False)
    resource_type    = Column(String(64), nullable=False)
    resource_name    = Column(String(256), nullable=True)
    assigned_at      = Column(DateTime(timezone=True), nullable=False,
                              default=lambda: datetime.now(timezone.utc))
    assigned_by      = Column(String(64), nullable=False, default="manual")
    cost_usd         = Column(Float, nullable=True)
    tags             = Column(JSON, nullable=False, default=dict)
