from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.models.actions import ActionAuditLog, CostAnomaly

router = APIRouter(prefix="/api/v1/anomalies", tags=["anomalies"])

VALID_STATUSES = {"active", "snoozed", "false_positive", "resolved"}


class AnomalyResponse(BaseModel):
    id:                str
    cloud_account_id:  str
    detected_date:     str
    actual_cost_usd:   float
    expected_cost_usd: float
    deviation_pct:     float
    status:            str
    snooze_until:      Optional[str]
    notes:             Optional[str]
    created_at:        str
    updated_at:        str

    class Config:
        from_attributes = True


class AnomalyStatusUpdate(BaseModel):
    status:      str
    snooze_until: Optional[str] = None   # ISO datetime, required when status=snoozed
    notes:        Optional[str] = None


def _row_to_dict(row: CostAnomaly) -> dict:
    return {
        "id":                str(row.id),
        "cloud_account_id":  str(row.cloud_account_id),
        "detected_date":     row.detected_date,
        "actual_cost_usd":   row.actual_cost_usd,
        "expected_cost_usd": row.expected_cost_usd,
        "deviation_pct":     row.deviation_pct,
        "status":            row.status,
        "snooze_until":      row.snooze_until.isoformat() if row.snooze_until else None,
        "notes":             row.notes,
        "created_at":        row.created_at.isoformat(),
        "updated_at":        row.updated_at.isoformat(),
    }


@router.get("/accounts/{account_id}", summary="List anomalies for a cloud account")
async def list_anomalies(
    account_id: uuid.UUID = Path(...),
    status_filter: Optional[str] = Query(None, alias="status"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    q = db.query(CostAnomaly).filter_by(cloud_account_id=account_id)
    if status_filter:
        q = q.filter(CostAnomaly.status == status_filter)
    rows = q.order_by(CostAnomaly.detected_date.desc()).all()
    return [_row_to_dict(r) for r in rows]


@router.patch("/{anomaly_id}", summary="Update anomaly status (snooze / false-positive / resolve)")
async def update_anomaly_status(
    anomaly_id: uuid.UUID = Path(...),
    body: AnomalyStatusUpdate = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    if body.status not in VALID_STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(VALID_STATUSES)}")

    row = db.query(CostAnomaly).filter_by(id=anomaly_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Anomaly not found")

    snooze_dt: Optional[datetime] = None
    if body.status == "snoozed":
        if not body.snooze_until:
            raise HTTPException(status_code=422, detail="snooze_until is required when status=snoozed")
        try:
            snooze_dt = datetime.fromisoformat(body.snooze_until)
        except ValueError:
            raise HTTPException(status_code=422, detail="snooze_until must be an ISO datetime string")

    row.status      = body.status
    row.snooze_until = snooze_dt
    if body.notes is not None:
        row.notes = body.notes
    row.updated_at  = datetime.now(timezone.utc)

    db.add(ActionAuditLog(
        performed_by=user_id,
        action_type=f"anomaly_{body.status}",
        entity_type="cost_anomaly",
        entity_id=str(anomaly_id),
        details={"previous_status": row.status, "notes": body.notes},
    ))
    db.commit()
    return _row_to_dict(row)
