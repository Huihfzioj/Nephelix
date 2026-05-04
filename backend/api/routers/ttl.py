from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field

from backend.api.auth.jwt import get_current_user_id
from backend.api.deps import get_cloud_account_service, get_finops_service
from backend.api.models.finops import TTLPolicy
from backend.api.services.cloud_accounts import CloudAccountService
from backend.finops.service import FinOpsService

router = APIRouter(prefix="/api/v1/ttl", tags=["ttl"])


class TTLPolicyCreate(BaseModel):
    name:           str   = Field(..., min_length=1, max_length=128)
    resource_type:  str   = Field(..., description="ec2_instance|rds_instance|volume|snapshot")
    max_age_hours:  int   = Field(..., ge=1, description="Max allowed age in hours")
    action:         str   = Field("notify", description="notify|stop|terminate")
    tag_filter_key: Optional[str] = None
    tag_filter_val: Optional[str] = None
    enabled:        bool  = True


class TTLPolicyResponse(BaseModel):
    id:             uuid.UUID
    account_id:     uuid.UUID
    name:           str
    resource_type:  str
    max_age_hours:  int
    action:         str
    tag_filter_key: Optional[str]
    tag_filter_val: Optional[str]
    enabled:        bool
    created_at:     datetime

    class Config:
        from_attributes = True


def _get_db(fo_svc: FinOpsService = Depends(get_finops_service)):
    return fo_svc.db


def _check_account(
    account_id: uuid.UUID,
    user_id: uuid.UUID,
    ca_svc: CloudAccountService,
    org_id: Optional[uuid.UUID] = None,
):
    if org_id:
        try:
            return ca_svc.get_account(user_id, org_id, account_id)
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
    else:
        try:
            return ca_svc.get_personal_account(user_id, account_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))


# ── Personal account TTL policies ──────────────────────────────────────

@router.get(
    "/accounts/{account_id}/policies",
    response_model=list[TTLPolicyResponse],
)
async def list_policies(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc)
    return fo_svc.db.query(TTLPolicy).filter_by(account_id=account_id).all()


@router.post(
    "/accounts/{account_id}/policies",
    response_model=TTLPolicyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_policy(
    account_id: uuid.UUID = Path(...),
    body:       TTLPolicyCreate = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc)
    pol = TTLPolicy(account_id=account_id, **body.model_dump())
    fo_svc.db.add(pol)
    fo_svc.db.commit()
    fo_svc.db.refresh(pol)
    return pol


@router.put(
    "/accounts/{account_id}/policies/{policy_id}",
    response_model=TTLPolicyResponse,
)
async def update_policy(
    account_id: uuid.UUID = Path(...),
    policy_id:  uuid.UUID = Path(...),
    body:       TTLPolicyCreate = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc)
    pol = fo_svc.db.query(TTLPolicy).filter_by(id=policy_id, account_id=account_id).first()
    if not pol:
        raise HTTPException(status_code=404, detail="TTL policy not found")
    for k, v in body.model_dump().items():
        setattr(pol, k, v)
    fo_svc.db.commit()
    fo_svc.db.refresh(pol)
    return pol


@router.delete(
    "/accounts/{account_id}/policies/{policy_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_policy(
    account_id: uuid.UUID = Path(...),
    policy_id:  uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc)
    pol = fo_svc.db.query(TTLPolicy).filter_by(id=policy_id, account_id=account_id).first()
    if not pol:
        raise HTTPException(status_code=404, detail="TTL policy not found")
    fo_svc.db.delete(pol)
    fo_svc.db.commit()


# ── Org-scoped TTL policies ─────────────────────────────────────────────

@router.get(
    "/orgs/{org_id}/accounts/{account_id}/policies",
    response_model=list[TTLPolicyResponse],
)
async def list_org_policies(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc, org_id=org_id)
    return fo_svc.db.query(TTLPolicy).filter_by(account_id=account_id).all()


@router.post(
    "/orgs/{org_id}/accounts/{account_id}/policies",
    response_model=TTLPolicyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_org_policy(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    body:       TTLPolicyCreate = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc, org_id=org_id)
    pol = TTLPolicy(account_id=account_id, **body.model_dump())
    fo_svc.db.add(pol)
    fo_svc.db.commit()
    fo_svc.db.refresh(pol)
    return pol


@router.put(
    "/orgs/{org_id}/accounts/{account_id}/policies/{policy_id}",
    response_model=TTLPolicyResponse,
)
async def update_org_policy(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    policy_id:  uuid.UUID = Path(...),
    body:       TTLPolicyCreate = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc, org_id=org_id)
    pol = fo_svc.db.query(TTLPolicy).filter_by(id=policy_id, account_id=account_id).first()
    if not pol:
        raise HTTPException(status_code=404, detail="TTL policy not found")
    for k, v in body.model_dump().items():
        setattr(pol, k, v)
    fo_svc.db.commit()
    fo_svc.db.refresh(pol)
    return pol


@router.delete(
    "/orgs/{org_id}/accounts/{account_id}/policies/{policy_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_org_policy(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    policy_id:  uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    _check_account(account_id, user_id, ca_svc, org_id=org_id)
    pol = fo_svc.db.query(TTLPolicy).filter_by(id=policy_id, account_id=account_id).first()
    if not pol:
        raise HTTPException(status_code=404, detail="TTL policy not found")
    fo_svc.db.delete(pol)
    fo_svc.db.commit()
