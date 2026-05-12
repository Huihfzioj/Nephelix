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

    # ── 4. Policy adoption notifications ─────────────────────────────────────
    try:
        from backend.api.db.models import PolicyAdoptionRequest as AdoptionReq
        from backend.api.models.user import OrgMembership, OrgRole

        # Admin view: pending adoption requests in orgs where this user is admin
        admin_org_ids = [
            str(m.org_id)
            for m in db.query(OrgMembership).filter(
                OrgMembership.user_id == user_id,
                OrgMembership.role == OrgRole.ADMIN,
            ).all()
        ]
        if admin_org_ids:
            pending_adoptions = (
                db.query(AdoptionReq)
                .filter(
                    AdoptionReq.org_id.in_(admin_org_ids),
                    AdoptionReq.status == "pending",
                )
                .order_by(AdoptionReq.created_at.desc())
                .limit(10)
                .all()
            )
            for ar in pending_adoptions:
                notifications.append({
                    "id":        f"adoption-pending-{ar.id}",
                    "type":      "adoption_request_pending",
                    "title":     "Policy adoption requested",
                    "message":   f"{ar.requester_email} wants to adopt \"{ar.policy_name}\" org-wide",
                    "severity":  "info",
                    "fired_at":  ar.created_at.isoformat(),
                    "meta":      {"request_id": ar.id, "policy_id": ar.policy_id},
                })

        # Member view: recently reviewed requests that the member hasn't acknowledged
        reviewed = (
            db.query(AdoptionReq)
            .filter(
                AdoptionReq.requester_id == str(user_id),
                AdoptionReq.status.in_(["approved", "rejected"]),
                AdoptionReq.reviewed_at >= cutoff,
                AdoptionReq.member_acknowledged == False,
            )
            .order_by(AdoptionReq.reviewed_at.desc())
            .limit(10)
            .all()
        )
        for ar in reviewed:
            notifications.append({
                "id":       f"adoption-reviewed-{ar.id}",
                "type":     f"adoption_request_{ar.status}",
                "title":    f"Adoption request {ar.status}",
                "message":  ar.admin_note or (
                    "Your policy adoption was approved"
                    if ar.status == "approved"
                    else "Your policy adoption was rejected"
                ),
                "severity": "info" if ar.status == "approved" else "warning",
                "fired_at": ar.reviewed_at.isoformat(),
                "meta":     {"request_id": ar.id, "policy_id": ar.policy_id},
            })
    except Exception:
        pass

    # Sort all by fired_at desc
    notifications.sort(key=lambda n: n["fired_at"], reverse=True)
    return notifications[:30]
