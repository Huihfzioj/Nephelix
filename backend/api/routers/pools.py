from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.services.pools import PoolService

router = APIRouter(prefix="/api/v1/pools", tags=["pools"])


# ── Request / Response models ──────────────────────────────────────────────────

class PoolCreate(BaseModel):
    name:               str            = Field(..., min_length=1, max_length=128)
    description:        Optional[str]  = None
    parent_id:          Optional[uuid.UUID] = None
    monthly_budget_usd: Optional[float] = Field(None, ge=0)
    daily_budget_usd:   Optional[float] = Field(None, ge=0)
    total_budget_usd:   Optional[float] = Field(None, ge=0)
    color:              str            = Field(default="#6366f1", max_length=16)
    org_id:             Optional[uuid.UUID] = None


class PoolUpdate(BaseModel):
    name:               Optional[str]   = None
    description:        Optional[str]   = None
    parent_id:          Optional[uuid.UUID] = None
    monthly_budget_usd: Optional[float] = None
    daily_budget_usd:   Optional[float] = None
    total_budget_usd:   Optional[float] = None
    color:              Optional[str]   = None


class PoolResponse(BaseModel):
    id:                 uuid.UUID
    name:               str
    description:        Optional[str]
    parent_id:          Optional[uuid.UUID]
    user_id:            Optional[uuid.UUID]
    org_id:             Optional[uuid.UUID]
    monthly_budget_usd: Optional[float]
    daily_budget_usd:   Optional[float]
    total_budget_usd:   Optional[float]
    color:              Optional[str]
    created_at:         datetime

    class Config:
        from_attributes = True


class RuleCreate(BaseModel):
    rule_type:    str            = Field(..., pattern="^(tag|account|cloud_type|name_pattern)$")
    tag_key:      Optional[str]  = None
    tag_value:    Optional[str]  = None
    account_id:   Optional[uuid.UUID] = None
    cloud_type:   Optional[str]  = None
    name_pattern: Optional[str]  = None
    priority:     int            = Field(default=100, ge=1, le=999)


class RuleResponse(BaseModel):
    id:           uuid.UUID
    pool_id:      uuid.UUID
    rule_type:    str
    tag_key:      Optional[str]
    tag_value:    Optional[str]
    account_id:   Optional[uuid.UUID]
    cloud_type:   Optional[str]
    name_pattern: Optional[str]
    priority:     int
    created_at:   datetime

    class Config:
        from_attributes = True


class AssignmentCreate(BaseModel):
    cloud_account_id: uuid.UUID
    resource_id:      str
    resource_type:    str
    resource_name:    Optional[str]  = None
    cost_usd:         Optional[float] = None


class AssignmentResponse(BaseModel):
    id:               uuid.UUID
    pool_id:          uuid.UUID
    cloud_account_id: uuid.UUID
    resource_id:      str
    resource_type:    str
    resource_name:    Optional[str]
    assigned_at:      datetime
    assigned_by:      str
    cost_usd:         Optional[float]

    class Config:
        from_attributes = True


# ── Dependency ─────────────────────────────────────────────────────────────────

def _get_svc(db: Session = Depends(get_db)) -> PoolService:
    return PoolService(db)


# ── Pool endpoints ─────────────────────────────────────────────────────────────

@router.get("/", response_model=list[PoolResponse])
async def list_pools(
    org_id:  Optional[uuid.UUID] = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.list_pools(
        user_id=user_id if not org_id else None,
        org_id=org_id,
    )


@router.post("/", response_model=PoolResponse, status_code=status.HTTP_201_CREATED)
async def create_pool(
    body:    PoolCreate,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.create_pool(
        body.name,
        user_id=None if body.org_id else user_id,
        org_id=body.org_id,
        description=body.description,
        parent_id=body.parent_id,
        monthly_budget_usd=body.monthly_budget_usd,
        daily_budget_usd=body.daily_budget_usd,
        total_budget_usd=body.total_budget_usd,
        color=body.color,
    )


@router.get("/chargeback")
async def chargeback_report(
    org_id:  Optional[uuid.UUID] = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.chargeback_report(
        user_id=user_id if not org_id else None,
        org_id=org_id,
    )


@router.get("/{pool_id}", response_model=PoolResponse)
async def get_pool(
    pool_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    try:
        return svc.get_pool(pool_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.patch("/{pool_id}", response_model=PoolResponse)
async def update_pool(
    pool_id: uuid.UUID = Path(...),
    body:    PoolUpdate = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    try:
        return svc.update_pool(pool_id, **body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete("/{pool_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_pool(
    pool_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    try:
        svc.delete_pool(pool_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── Rule endpoints ─────────────────────────────────────────────────────────────

@router.get("/{pool_id}/rules", response_model=list[RuleResponse])
async def list_rules(
    pool_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.list_rules(pool_id)


@router.post("/{pool_id}/rules", response_model=RuleResponse, status_code=status.HTTP_201_CREATED)
async def create_rule(
    pool_id: uuid.UUID = Path(...),
    body:    RuleCreate = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.create_rule(
        pool_id,
        body.rule_type,
        tag_key=body.tag_key,
        tag_value=body.tag_value,
        account_id=body.account_id,
        cloud_type=body.cloud_type,
        name_pattern=body.name_pattern,
        priority=body.priority,
    )


@router.delete("/{pool_id}/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(
    pool_id: uuid.UUID = Path(...),
    rule_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    try:
        svc.delete_rule(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── Assignment endpoints ───────────────────────────────────────────────────────

@router.get("/{pool_id}/assignments", response_model=list[AssignmentResponse])
async def list_assignments(
    pool_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.list_assignments(pool_id)


@router.post(
    "/{pool_id}/assignments",
    response_model=AssignmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def assign_resource(
    pool_id: uuid.UUID = Path(...),
    body:    AssignmentCreate = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     PoolService = Depends(_get_svc),
):
    return svc.assign_resource(
        pool_id,
        body.cloud_account_id,
        resource_id=body.resource_id,
        resource_type=body.resource_type,
        resource_name=body.resource_name,
        cost_usd=body.cost_usd,
        assigned_by="manual",
    )


@router.delete("/{pool_id}/assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_assignment(
    pool_id:       uuid.UUID = Path(...),
    assignment_id: uuid.UUID = Path(...),
    user_id:       uuid.UUID = Depends(get_current_user_id),
    svc:           PoolService = Depends(_get_svc),
):
    try:
        svc.remove_assignment(assignment_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
