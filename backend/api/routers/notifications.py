from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])

_LOOKBACK_DAYS = 7


@router.get("")
def list_notifications(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    """Aggregated recent notifications for the current user."""
    from backend.api.models.cloud import CloudAccount
    from backend.api.models.views import ResourceCountAlert

    cutoff = datetime.now(timezone.utc) - timedelta(days=_LOOKBACK_DAYS)
    notifications = []

    # ── 1. Fired count alerts ─────────────────────────────────────────────────
    alerts = (
        db.query(ResourceCountAlert)
        .filter(
            ResourceCountAlert.user_id == user_id,
            ResourceCountAlert.last_fired != None,
            ResourceCountAlert.last_fired >= cutoff,
        )
        .order_by(ResourceCountAlert.last_fired.desc())
        .limit(20)
        .all()
    )
    for a in alerts:
        notifications.append({
            "id":         f"count-alert-{a.id}",
            "type":       "count_alert_fired",
            "title":      f"Count alert: {a.name}",
            "message":    f"Count {a.last_count} triggered condition (count {a.operator} {a.threshold})",
            "severity":   "warning",
            "fired_at":   a.last_fired.isoformat(),
        })

    # ── 2. Recent active cost anomalies ───────────────────────────────────────
    try:
        from backend.api.models.actions import CostAnomaly
        user_account_ids = [
            a.id for a in
            db.query(CloudAccount).filter(CloudAccount.user_id == user_id).all()
        ]
        if user_account_ids:
            anomalies = (
                db.query(CostAnomaly)
                .filter(
                    CostAnomaly.cloud_account_id.in_(user_account_ids),
                    CostAnomaly.status == "active",
                    CostAnomaly.created_at >= cutoff,
                )
                .order_by(CostAnomaly.created_at.desc())
                .limit(10)
                .all()
            )
            for an in anomalies:
                notifications.append({
                    "id":       f"anomaly-{an.id}",
                    "type":     "anomaly_detected",
                    "title":    "Cost anomaly detected",
                    "message":  f"{an.detected_date} — actual ${an.actual_cost_usd:.2f} vs expected ${an.expected_cost_usd:.2f} (+{an.deviation_pct:.0f}%)",
                    "severity": "error" if an.deviation_pct >= 100 else "warning",
                    "fired_at": an.created_at.isoformat(),
                })
    except Exception:
        pass

    # ── 3. Pending recommendation actions ─────────────────────────────────────
    try:
        from backend.api.models.actions import RecommendationAction
        if user_account_ids:
            pending = (
                db.query(RecommendationAction)
                .filter(
                    RecommendationAction.cloud_account_id.in_(user_account_ids),
                    RecommendationAction.status == "pending",
                    RecommendationAction.created_at >= cutoff,
                )
                .order_by(RecommendationAction.created_at.desc())
                .limit(10)
                .all()
            )
            for p in pending:
                notifications.append({
                    "id":       f"action-{p.id}",
                    "type":     "recommendation_pending",
                    "title":    p.title,
                    "message":  f"Potential saving: ${p.potential_savings_usd:.2f}/mo" if p.potential_savings_usd else p.description or "",
                    "severity": "info",
                    "fired_at": p.created_at.isoformat(),
                })
    except Exception:
        pass

    # Sort all by fired_at desc
    notifications.sort(key=lambda n: n["fired_at"], reverse=True)
    return notifications[:30]
