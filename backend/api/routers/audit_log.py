from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.models.actions import ActionAuditLog

router = APIRouter(prefix="/api/v1/audit-log", tags=["audit-log"])


def _row_to_dict(row: ActionAuditLog) -> dict:
    return {
        "id":           str(row.id),
        "performed_by": str(row.performed_by),
        "action_type":  row.action_type,
        "entity_type":  row.entity_type,
        "entity_id":    row.entity_id,
        "details":      row.details,
        "created_at":   row.created_at.isoformat(),
    }


@router.get("", summary="List audit log entries")
async def list_audit_log(
    entity_type:  Optional[str]       = Query(None),
    action_type:  Optional[str]       = Query(None),
    performed_by: Optional[uuid.UUID] = Query(None),
    limit:        int                 = Query(100, ge=1, le=500),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    q = db.query(ActionAuditLog)
    if entity_type:
        q = q.filter(ActionAuditLog.entity_type == entity_type)
    if action_type:
        q = q.filter(ActionAuditLog.action_type == action_type)
    if performed_by:
        q = q.filter(ActionAuditLog.performed_by == performed_by)
    rows = q.order_by(ActionAuditLog.created_at.desc()).limit(limit).all()
    return [_row_to_dict(r) for r in rows]
