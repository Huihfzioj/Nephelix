from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.models.cloud import CloudAccount, CloudAccountStatus
from backend.api.services.cloud_accounts import CloudAccountService
from backend.api.services.schedules import ScheduleService
from backend.api.deps import get_cloud_account_service

router = APIRouter(prefix="/api/v1/schedules", tags=["schedules"])

_DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ── request / response models ─────────────────────────────────────────────────

class ScheduleCreate(BaseModel):
    name:             str         = Field(..., min_length=1, max_length=128)
    start_time:       Optional[str] = Field(None, pattern=r"^\d{2}:\d{2}$")
    stop_time:        Optional[str] = Field(None, pattern=r"^\d{2}:\d{2}$")
    days_of_week:     list[int]   = Field(default=[0, 1, 2, 3, 4], description="0=Mon…6=Sun")
    timezone:         str         = Field(default="UTC")
    resource_tag_key: Optional[str] = None
    resource_tag_val: Optional[str] = None


class ScheduleUpdate(BaseModel):
    name:             Optional[str]      = None
    start_time:       Optional[str]      = None
    stop_time:        Optional[str]      = None
    days_of_week:     Optional[list[int]] = None
    timezone:         Optional[str]      = None
    enabled:          Optional[bool]     = None
    resource_tag_key: Optional[str]      = None
    resource_tag_val: Optional[str]      = None


class ScheduleResponse(BaseModel):
    id:               uuid.UUID
    account_id:       uuid.UUID
    name:             str
    start_time:       Optional[str]
    stop_time:        Optional[str]
    days_of_week:     list[int]
    timezone:         str
    enabled:          bool
    resource_tag_key: Optional[str]
    resource_tag_val: Optional[str]
    created_at:       datetime

    class Config:
        from_attributes = True


# ── helpers ───────────────────────────────────────────────────────────────────

def _get_svc(db: Session = Depends(get_db)) -> ScheduleService:
    return ScheduleService(db)


def _verify_account_access(
    account_id: uuid.UUID,
    user_id: uuid.UUID,
    ca_svc: CloudAccountService,
) -> CloudAccount:
    """Returns the account if the user owns it (personal or org member)."""
    try:
        return ca_svc.get_personal_account(user_id, account_id)
    except ValueError:
        pass
    raise HTTPException(status_code=404, detail="Cloud account not found or access denied")


# ── endpoints ─────────────────────────────────────────────────────────────────

@router.get("/accounts/{account_id}", response_model=list[ScheduleResponse])
async def list_schedules(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        ScheduleService    = Depends(_get_svc),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
):
    _verify_account_access(account_id, user_id, ca_svc)
    return svc.list_for_account(account_id)


@router.post(
    "/accounts/{account_id}",
    response_model=ScheduleResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_schedule(
    account_id: uuid.UUID = Path(...),
    body:       ScheduleCreate = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        ScheduleService    = Depends(_get_svc),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
):
    _verify_account_access(account_id, user_id, ca_svc)
    if not body.start_time and not body.stop_time:
        raise HTTPException(status_code=422, detail="At least one of start_time or stop_time is required")
    return svc.create(
        account_id=account_id,
        name=body.name,
        start_time=body.start_time,
        stop_time=body.stop_time,
        days_of_week=body.days_of_week,
        tz=body.timezone,
        resource_tag_key=body.resource_tag_key,
        resource_tag_val=body.resource_tag_val,
    )


@router.patch("/{schedule_id}", response_model=ScheduleResponse)
async def update_schedule(
    schedule_id: uuid.UUID = Path(...),
    body:        ScheduleUpdate = ...,
    user_id:     uuid.UUID = Depends(get_current_user_id),
    svc:         ScheduleService = Depends(_get_svc),
):
    try:
        return svc.update(
            schedule_id,
            **{k: v for k, v in body.model_dump(exclude_none=True).items()},
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete("/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_schedule(
    schedule_id: uuid.UUID = Path(...),
    user_id:     uuid.UUID = Depends(get_current_user_id),
    svc:         ScheduleService = Depends(_get_svc),
):
    try:
        svc.delete(schedule_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{schedule_id}/execute", summary="Manually trigger schedule execution")
async def execute_schedule(
    schedule_id: uuid.UUID = Path(...),
    user_id:     uuid.UUID = Depends(get_current_user_id),
    svc:         ScheduleService = Depends(_get_svc),
    ca_svc:      CloudAccountService = Depends(get_cloud_account_service),
    db:          Session = Depends(get_db),
):
    """
    Force-trigger the START action of this schedule right now, bypassing the
    time/day check. Useful for testing and one-off operations.
    """
    import json
    from backend.finops.scheduler import _run_action

    try:
        rec = svc.get(schedule_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    account = db.query(CloudAccount).filter_by(id=rec.account_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Cloud account not found")

    from backend.api.deps import get_vault_manager
    vault = get_vault_manager()
    try:
        vault_name = (
            ca_svc._user_vault(account.user_id)
            if account.user_id
            else ca_svc._org_vault(account.org_id)
        )
        creds = json.loads(vault.get_secret(vault_name, account.credentials_ref))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not load credentials: {exc}")

    # Determine action: prefer start; fall back to stop if schedule is stop-only
    action = "start" if rec.start_time else "stop"
    try:
        result = _run_action(action, rec, creds, account.cloud_type.value)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return {"action": result or "no matching instances found"}
