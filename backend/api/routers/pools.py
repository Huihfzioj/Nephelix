from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.deps import get_finops_service
from backend.api.services.pools import PoolService
from backend.finops.service import FinOpsService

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


# ── Unit metrics endpoints ─────────────────────────────────────────────────────

class UnitMetricCreate(BaseModel):
    name:         str   = Field(..., min_length=1, max_length=128,
                                description="Metric name, e.g. 'active users'")
    value:        float = Field(..., gt=0)
    period_month: str   = Field(..., pattern=r"^\d{4}-\d{2}$",
                                description="YYYY-MM, e.g. '2026-05'")


class UnitMetricResponse(BaseModel):
    id:           uuid.UUID
    pool_id:      uuid.UUID
    name:         str
    value:        float
    period_month: str
    created_at:   datetime

    class Config:
        from_attributes = True


class UnitEconomicsEntry(BaseModel):
    name:              str
    period_month:      str
    metric_value:      float
    pool_cost_usd:     float
    cost_per_unit_usd: float


@router.get("/{pool_id}/unit-metrics", response_model=list[UnitMetricResponse])
async def list_unit_metrics(
    pool_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.actions import UnitMetric
    return db.query(UnitMetric).filter_by(pool_id=pool_id).order_by(
        UnitMetric.period_month.desc(), UnitMetric.name
    ).all()


@router.post("/{pool_id}/unit-metrics", response_model=UnitMetricResponse,
             status_code=status.HTTP_201_CREATED)
async def upsert_unit_metric(
    pool_id: uuid.UUID = Path(...),
    body:    UnitMetricCreate = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.actions import UnitMetric
    existing = db.query(UnitMetric).filter_by(
        pool_id=pool_id, name=body.name, period_month=body.period_month
    ).first()
    if existing:
        existing.value = body.value
        db.commit()
        db.refresh(existing)
        return existing
    row = UnitMetric(pool_id=pool_id, name=body.name, value=body.value,
                     period_month=body.period_month)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@router.delete("/{pool_id}/unit-metrics/{metric_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_unit_metric(
    pool_id:   uuid.UUID = Path(...),
    metric_id: uuid.UUID = Path(...),
    user_id:   uuid.UUID = Depends(get_current_user_id),
    db:        Session   = Depends(get_db),
):
    from backend.api.models.actions import UnitMetric
    row = db.query(UnitMetric).filter_by(id=metric_id, pool_id=pool_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Unit metric not found")
    db.delete(row)
    db.commit()


@router.post("/{pool_id}/sync-resources")
async def sync_pool_resources(
    pool_id: uuid.UUID      = Path(...),
    user_id: uuid.UUID      = Depends(get_current_user_id),
    fo_svc:  FinOpsService  = Depends(get_finops_service),
):
    """Scan all relevant cloud accounts and auto-assign resources matching this pool's rules."""
    try:
        return fo_svc.sync_pool_resources(pool_id, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/{pool_id}/unit-economics", response_model=list[UnitEconomicsEntry])
async def get_unit_economics(
    pool_id: uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
    svc:     PoolService = Depends(_get_svc),
):
    from backend.api.models.actions import UnitMetric
    metrics = db.query(UnitMetric).filter_by(pool_id=pool_id).all()
    if not metrics:
        return []

    # Get pool cost from latest chargeback report entry
    try:
        report = svc.chargeback_report(user_id=user_id)
        pool_entry = next((e for e in report if str(e["pool_id"]) == str(pool_id)), None)
        pool_cost = pool_entry["total_cost_usd"] if pool_entry else 0.0
    except Exception:
        pool_cost = 0.0

    result = []
    for m in metrics:
        cost_per_unit = round(pool_cost / m.value, 4) if m.value > 0 else 0.0
        result.append(UnitEconomicsEntry(
            name=m.name,
            period_month=m.period_month,
            metric_value=m.value,
            pool_cost_usd=round(pool_cost, 2),
            cost_per_unit_usd=cost_per_unit,
        ))
    return result
