from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, JSON, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from backend.api.models.user import Base


class CostAnomaly(Base):
    """Persisted cost anomaly with user-controlled status."""
    __tablename__ = "cost_anomalies"
    __table_args__ = (UniqueConstraint("cloud_account_id", "detected_date"),)

    id               = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cloud_account_id = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    detected_date    = Column(String(10), nullable=False)   # YYYY-MM-DD
    actual_cost_usd  = Column(Float, nullable=False)
    expected_cost_usd= Column(Float, nullable=False)
    deviation_pct    = Column(Float, nullable=False)
    status           = Column(String(16), nullable=False, default="active")  # active|snoozed|false_positive|resolved
    snooze_until     = Column(DateTime(timezone=True), nullable=True)
    notes            = Column(Text, nullable=True)
    created_at       = Column(DateTime(timezone=True), nullable=False,
                              default=lambda: datetime.now(timezone.utc))
    updated_at       = Column(DateTime(timezone=True), nullable=False,
                              default=lambda: datetime.now(timezone.utc))


class ServiceCostAnomaly(Base):
    """Persisted per-service anomaly — one row per service per anomalous day."""
    __tablename__ = "service_cost_anomalies"
    __table_args__ = (UniqueConstraint("cloud_account_id", "detected_date", "service_name"),)

    id                = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cloud_account_id  = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                               nullable=False, index=True)
    detected_date     = Column(String(10), nullable=False)   # YYYY-MM-DD
    service_name      = Column(String(200), nullable=False)
    actual_cost_usd   = Column(Float, nullable=False)
    expected_cost_usd = Column(Float, nullable=False)
    deviation_pct     = Column(Float, nullable=False)
    z_score           = Column(Float, nullable=False, default=0.0)
    status            = Column(String(16), nullable=False, default="active")  # active|snoozed|false_positive|resolved
    created_at        = Column(DateTime(timezone=True), nullable=False,
                               default=lambda: datetime.now(timezone.utc))
    updated_at        = Column(DateTime(timezone=True), nullable=False,
                               default=lambda: datetime.now(timezone.utc))


class RecommendationAction(Base):
    """Persisted recommendation with human-in-the-loop approval state."""
    __tablename__ = "recommendation_actions"

    id                  = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cloud_account_id    = Column(UUID(as_uuid=True), ForeignKey("cloud_accounts.id", ondelete="CASCADE"),
                                 nullable=False, index=True)
    recommendation_type = Column(String(64), nullable=False)   # rightsizing|ri_sp|orphan|cost
    resource_id         = Column(String(512), nullable=True)
    resource_type       = Column(String(64), nullable=True)
    title               = Column(String(256), nullable=False)
    description         = Column(Text, nullable=True)
    potential_savings_usd = Column(Float, nullable=True)
    status              = Column(String(16), nullable=False, default="pending")  # pending|approved|dismissed|snoozed
    snooze_until        = Column(DateTime(timezone=True), nullable=True)
    reviewed_by         = Column(UUID(as_uuid=True), nullable=True)
    reviewed_at         = Column(DateTime(timezone=True), nullable=True)
    created_at          = Column(DateTime(timezone=True), nullable=False,
                                 default=lambda: datetime.now(timezone.utc))
    updated_at          = Column(DateTime(timezone=True), nullable=False,
                                 default=lambda: datetime.now(timezone.utc))


class ActionAuditLog(Base):
    """Immutable audit trail of every state-changing action."""
    __tablename__ = "action_audit_log"

    id           = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    performed_by = Column(UUID(as_uuid=True), nullable=False, index=True)
    action_type  = Column(String(64), nullable=False)   # approve_recommendation|snooze_anomaly|etc.
    entity_type  = Column(String(64), nullable=False)
    entity_id    = Column(String(128), nullable=True)
    details      = Column(JSON, nullable=True)
    created_at   = Column(DateTime(timezone=True), nullable=False,
                          default=lambda: datetime.now(timezone.utc))


class UnitMetric(Base):
    """Cost-per-unit denominator values attached to a pool."""
    __tablename__ = "unit_metrics"
    __table_args__ = (UniqueConstraint("pool_id", "name", "period_month"),)

    id           = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pool_id      = Column(UUID(as_uuid=True), ForeignKey("pools.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    name         = Column(String(128), nullable=False)   # e.g. "active users"
    value        = Column(Float, nullable=False)
    period_month = Column(String(7), nullable=False)     # YYYY-MM
    created_at   = Column(DateTime(timezone=True), nullable=False,
                          default=lambda: datetime.now(timezone.utc))
