from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.models.finops import AlertType
from backend.api.services.alert_destinations import AlertDestinationService
from backend.api.services.cloud_accounts import CloudAccountService
from backend.api.deps import get_cloud_account_service

router = APIRouter(prefix="/api/v1/alerts", tags=["alerts"])

_VALID_EVENTS = {
    "budget_exceeded", "anomaly_detected", "orphan_found", "pool_budget_exceeded",
}

_DEFAULT_EVENTS = [
    "budget_exceeded", "anomaly_detected", "orphan_found", "pool_budget_exceeded",
]


# ── request / response models ─────────────────────────────────────────────────

class AlertCreate(BaseModel):
    type:        AlertType
    destination: str = Field(..., min_length=3, max_length=512)
    events:      list[str] = Field(default=_DEFAULT_EVENTS)


class AlertResponse(BaseModel):
    id:          uuid.UUID
    account_id:  uuid.UUID
    type:        AlertType
    destination: str
    events:      list[str]
    enabled:     bool
    created_at:  datetime

    class Config:
        from_attributes = True


# ── helpers ───────────────────────────────────────────────────────────────────

def _get_svc(db: Session = Depends(get_db)) -> AlertDestinationService:
    return AlertDestinationService(db)


def _verify_account(
    account_id: uuid.UUID,
    user_id: uuid.UUID,
    ca_svc: CloudAccountService,
):
    try:
        return ca_svc.get_personal_account(user_id, account_id)
    except ValueError:
        pass
    raise HTTPException(status_code=404, detail="Cloud account not found or access denied")


# ── endpoints ─────────────────────────────────────────────────────────────────

@router.get("/accounts/{account_id}", response_model=list[AlertResponse])
async def list_alerts(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        AlertDestinationService = Depends(_get_svc),
    ca_svc:     CloudAccountService     = Depends(get_cloud_account_service),
):
    _verify_account(account_id, user_id, ca_svc)
    return svc.list_for_account(account_id)


@router.post(
    "/accounts/{account_id}",
    response_model=AlertResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_alert(
    account_id: uuid.UUID = Path(...),
    body:       AlertCreate = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        AlertDestinationService = Depends(_get_svc),
    ca_svc:     CloudAccountService     = Depends(get_cloud_account_service),
):
    _verify_account(account_id, user_id, ca_svc)
    bad = [e for e in body.events if e not in _VALID_EVENTS]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown events: {bad}")
    return svc.create(account_id, body.type, body.destination, body.events)


@router.post("/{dest_id}/toggle", response_model=AlertResponse)
async def toggle_alert(
    dest_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     AlertDestinationService = Depends(_get_svc),
):
    try:
        return svc.toggle(dest_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/my-destinations")
async def list_my_destinations(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    """All alert destinations across every cloud account owned by the current user."""
    from backend.api.models.cloud import CloudAccount, CloudAccountStatus
    from backend.api.models.finops import AlertDestination
    account_ids = [
        a.id for a in
        db.query(CloudAccount).filter(
            CloudAccount.user_id == user_id,
            CloudAccount.status == CloudAccountStatus.ACTIVE,
        ).all()
    ]
    if not account_ids:
        return []
    dests = (
        db.query(AlertDestination)
        .filter(AlertDestination.account_id.in_(account_ids), AlertDestination.enabled == True)
        .all()
    )
    return [
        {
            "id":          str(d.id),
            "account_id":  str(d.account_id),
            "type":        d.type.value,
            "destination": d.destination,
            "events":      d.events,
        }
        for d in dests
    ]


@router.delete("/{dest_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_alert(
    dest_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     AlertDestinationService = Depends(_get_svc),
):
    try:
        svc.delete(dest_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
