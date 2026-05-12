from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.models.actions import ActionAuditLog, RecommendationAction

router = APIRouter(prefix="/api/v1/recommendation-actions", tags=["recommendation-actions"])

VALID_STATUSES = {"pending", "approved", "dismissed", "snoozed"}


class RecActionResponse(BaseModel):
    id:                    str
    cloud_account_id:      str
    recommendation_type:   str
    resource_id:           Optional[str]
    resource_type:         Optional[str]
    title:                 str
    description:           Optional[str]
    potential_savings_usd: Optional[float]
    status:                str
    snooze_until:          Optional[str]
    reviewed_by:           Optional[str]
    reviewed_at:           Optional[str]
    created_at:            str
    updated_at:            str


class RecActionUpdate(BaseModel):
    status:       str
    snooze_until: Optional[str] = None
    notes:        Optional[str] = None


def _row_to_dict(row: RecommendationAction) -> dict:
    return {
        "id":                    str(row.id),
        "cloud_account_id":      str(row.cloud_account_id),
        "recommendation_type":   row.recommendation_type,
        "resource_id":           row.resource_id,
        "resource_type":         row.resource_type,
        "title":                 row.title,
        "description":           row.description,
        "potential_savings_usd": row.potential_savings_usd,
        "status":                row.status,
        "snooze_until":          row.snooze_until.isoformat() if row.snooze_until else None,
        "reviewed_by":           str(row.reviewed_by) if row.reviewed_by else None,
        "reviewed_at":           row.reviewed_at.isoformat() if row.reviewed_at else None,
        "created_at":            row.created_at.isoformat(),
        "updated_at":            row.updated_at.isoformat(),
    }


@router.get("", summary="List recommendation actions")
async def list_recommendation_actions(
    account_id:    Optional[uuid.UUID] = Query(None),
    status_filter: Optional[str]       = Query(None, alias="status"),
    rec_type:      Optional[str]       = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    q = db.query(RecommendationAction)
    if account_id:
        q = q.filter(RecommendationAction.cloud_account_id == account_id)
    if status_filter:
        q = q.filter(RecommendationAction.status == status_filter)
    if rec_type:
        q = q.filter(RecommendationAction.recommendation_type == rec_type)
    rows = q.order_by(RecommendationAction.created_at.desc()).all()
    return [_row_to_dict(r) for r in rows]


@router.patch("/{action_id}", summary="Approve, dismiss, or snooze a recommendation")
async def update_recommendation_action(
    action_id: uuid.UUID = Path(...),
    body: RecActionUpdate = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    if body.status not in VALID_STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(VALID_STATUSES)}")

    row = db.query(RecommendationAction).filter_by(id=action_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Recommendation action not found")

    snooze_dt: Optional[datetime] = None
    if body.status == "snoozed":
        if not body.snooze_until:
            raise HTTPException(status_code=422, detail="snooze_until is required when status=snoozed")
        try:
            snooze_dt = datetime.fromisoformat(body.snooze_until)
        except ValueError:
            raise HTTPException(status_code=422, detail="snooze_until must be an ISO datetime string")

    now = datetime.now(timezone.utc)
    row.status      = body.status
    row.snooze_until = snooze_dt
    row.reviewed_by  = user_id
    row.reviewed_at  = now
    row.updated_at   = now

    db.add(ActionAuditLog(
        performed_by=user_id,
        action_type=f"recommendation_{body.status}",
        entity_type="recommendation_action",
        entity_id=str(action_id),
        details={"title": row.title, "type": row.recommendation_type, "notes": body.notes},
    ))
    db.commit()
    return _row_to_dict(row)
