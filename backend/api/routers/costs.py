from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field

from backend.api.auth.jwt import get_current_user_id
from backend.api.deps import get_cloud_account_service, get_finops_service
from backend.api.models.cloud import CloudAccountStatus, CloudType
from backend.api.services.cloud_accounts import CloudAccountService
from backend.finops.cloud_validators import CredentialValidationError
from backend.finops.service import FinOpsService
from backend.shared.schemas.finops import (
    FinOpsReport,
    OrgCostAggregate,
    TagCostBreakdown,
    TTLViolation,
)

router = APIRouter(prefix="/api/v1/costs", tags=["costs"])


# ── Credential payloads ────────────────────────────────────────────────

class AwsCredentials(BaseModel):
    access_key_id: str
    secret_access_key: str


class AzureCredentials(BaseModel):
    client_id: str
    client_secret: str
    tenant_id: str
    subscription_id: str


class GcpCredentials(BaseModel):
    service_account_json: str = Field(..., description="Full service account JSON key as a string")
    project_id: str


class K8sCredentials(BaseModel):
    # One of: kubeconfig (base64 YAML) OR api_server + token
    kubeconfig:  Optional[str] = Field(None, description="Base64-encoded kubeconfig YAML")
    api_server:  Optional[str] = Field(None, description="Kubernetes API server URL")
    token:       Optional[str] = Field(None, description="Bearer token for API server auth")
    ca_cert:     Optional[str] = Field(None, description="Base64-encoded cluster CA certificate")
    verify_ssl:  bool          = Field(False, description="Verify TLS certificates")
    # Optional Prometheus/Thanos for historical usage metrics
    prometheus_url:      Optional[str] = Field(None, description="Prometheus/Thanos query endpoint")
    prometheus_user:     Optional[str] = None
    prometheus_password: Optional[str] = None
    # Cost model overrides (defaults match OptScale: $0.02/CPU-hr, $0.01/GB-hr)
    cpu_hourly_cost:    float = Field(0.02, description="USD per CPU-core per hour")
    memory_hourly_cost: float = Field(0.01, description="USD per GB of memory per hour")
    cluster_name: str = Field("k8s-cluster", description="Friendly cluster name shown in reports")


class RegisterCloudAccountRequest(BaseModel):
    alias: str = Field(..., min_length=1, max_length=128, description="Friendly name for this account")
    cloud_type: CloudType
    aws:        Optional[AwsCredentials]   = None
    azure:      Optional[AzureCredentials] = None
    gcp:        Optional[GcpCredentials]   = None
    kubernetes: Optional[K8sCredentials]   = None

    def credential_dict(self) -> dict:
        mapping = {
            CloudType.AWS:        self.aws,
            CloudType.AZURE:      self.azure,
            CloudType.GCP:        self.gcp,
            CloudType.KUBERNETES: self.kubernetes,
        }
        payload = mapping.get(self.cloud_type)
        if payload is None:
            raise ValueError(f"{self.cloud_type.value} credentials are required")
        return payload.model_dump(exclude_none=True)


# ── Response schema ────────────────────────────────────────────────────

class CloudAccountResponse(BaseModel):
    id:                   uuid.UUID
    org_id:               Optional[uuid.UUID]
    alias:                str
    cloud_type:           CloudType
    account_id:           Optional[str]
    status:               CloudAccountStatus
    error_message:        Optional[str]
    last_validated_at:    Optional[datetime]
    last_synced_at:       Optional[datetime]
    monthly_budget_usd:   Optional[float]
    daily_budget_usd:     Optional[float]
    alert_threshold_pct:  Optional[float]
    last_report_cost_usd: Optional[float]
    last_report_period:   Optional[str]
    created_at:           datetime

    class Config:
        from_attributes = True


class SetBudgetRequest(BaseModel):
    monthly_budget_usd:  Optional[float] = Field(None, ge=0, description="Monthly budget in USD; null to clear")
    daily_budget_usd:    Optional[float] = Field(None, ge=0, description="Daily budget in USD; null to clear")
    alert_threshold_pct: Optional[float] = Field(None, ge=1.0, le=100.0,
                                                   description="Fire alert when projected spend reaches X% of budget")


class AnomalyConfigRequest(BaseModel):
    threshold_pct: float = Field(50.0, ge=1.0, le=500.0,
                                  description="Flag anomaly when daily cost exceeds mean by X%")
    lookback_days: int   = Field(7, ge=1, le=90, description="Days used for baseline mean")


# ── Endpoints ──────────────────────────────────────────────────────────

@router.post(
    "/orgs/{org_id}/accounts",
    response_model=CloudAccountResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Connect a cloud account",
)
async def register_cloud_account(
    org_id:  uuid.UUID = Path(...),
    body:    RegisterCloudAccountRequest = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CloudAccountService = Depends(get_cloud_account_service),
):
    """
    Validate cloud credentials and store them securely in the org's Key Vault.
    Returns 400 if the credentials are rejected by the cloud provider.
    Requires org admin role.
    """
    try:
        creds = body.credential_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        return svc.register(user_id, org_id, body.alias, body.cloud_type, creds)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except CredentialValidationError as exc:
        raise HTTPException(status_code=400, detail=f"Credential validation failed: {exc}")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get(
    "/orgs/{org_id}/accounts",
    response_model=list[CloudAccountResponse],
    summary="List connected cloud accounts",
)
async def list_cloud_accounts(
    org_id:  uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CloudAccountService = Depends(get_cloud_account_service),
):
    try:
        return svc.list_accounts(user_id, org_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


@router.get(
    "/orgs/{org_id}/accounts/{account_id}",
    response_model=CloudAccountResponse,
    summary="Get a single cloud account",
)
async def get_cloud_account(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    try:
        return svc.get_account(user_id, org_id, account_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post(
    "/orgs/{org_id}/accounts/{account_id}/validate",
    response_model=CloudAccountResponse,
    summary="Re-validate stored credentials",
)
async def validate_cloud_account(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    """
    Re-fetch credentials from Key Vault and probe the cloud provider.
    Updates status to 'active' or 'invalid'. Requires org admin role.
    """
    try:
        return svc.validate_account(user_id, org_id, account_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete(
    "/orgs/{org_id}/accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disconnect a cloud account",
)
async def delete_cloud_account(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    """
    Remove the account record and soft-delete its credentials from Key Vault.
    Requires org admin role.
    """
    try:
        svc.delete_account(user_id, org_id, account_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── Personal cloud accounts (users without an org) ─────────────────────

@router.post(
    "/accounts",
    response_model=CloudAccountResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Connect a personal cloud account",
)
async def register_personal_cloud_account(
    body:    RegisterCloudAccountRequest = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CloudAccountService = Depends(get_cloud_account_service),
):
    """
    Connect a cloud account to the current user's personal vault.
    Used by solo users who are not part of any organization.
    """
    try:
        creds = body.credential_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        return svc.register_personal(user_id, body.alias, body.cloud_type, creds)
    except CredentialValidationError as exc:
        raise HTTPException(status_code=400, detail=f"Credential validation failed: {exc}")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get(
    "/accounts",
    response_model=list[CloudAccountResponse],
    summary="List personal cloud accounts",
)
async def list_personal_cloud_accounts(
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CloudAccountService = Depends(get_cloud_account_service),
):
    return svc.list_personal_accounts(user_id)


@router.get(
    "/accounts/{account_id}",
    response_model=CloudAccountResponse,
    summary="Get a personal cloud account",
)
async def get_personal_cloud_account(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    try:
        return svc.get_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post(
    "/accounts/{account_id}/validate",
    response_model=CloudAccountResponse,
    summary="Re-validate a personal cloud account",
)
async def validate_personal_cloud_account(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    try:
        return svc.validate_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete(
    "/accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disconnect a personal cloud account",
)
async def delete_personal_cloud_account(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    try:
        svc.delete_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── FinOps reports ─────────────────────────────────────────────────────

@router.post(
    "/orgs/{org_id}/accounts/{account_id}/report",
    response_model=FinOpsReport,
    summary="Fetch cost report for an org cloud account",
)
async def org_account_report(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.get_account(user_id, org_id, account_id)   # permission check
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        return fo_svc.generate_report(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post(
    "/accounts/{account_id}/report",
    response_model=FinOpsReport,
    summary="Fetch cost report for a personal cloud account",
)
async def personal_account_report(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.get_personal_account(user_id, account_id)  # permission check
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        return fo_svc.generate_report(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── Budget management ──────────────────────────────────────────────────

@router.patch(
    "/accounts/{account_id}/budget",
    response_model=CloudAccountResponse,
    summary="Set budgets and alert threshold for a personal cloud account",
)
async def set_personal_account_budget(
    account_id: uuid.UUID = Path(...),
    body:       SetBudgetRequest = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    _s = body.model_fields_set
    try:
        return svc.set_budget(
            user_id, account_id,
            budget_usd=body.monthly_budget_usd if 'monthly_budget_usd' in _s else ...,
            daily_budget_usd=body.daily_budget_usd if 'daily_budget_usd' in _s else ...,
            alert_threshold_pct=body.alert_threshold_pct if 'alert_threshold_pct' in _s else ...,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.patch(
    "/orgs/{org_id}/accounts/{account_id}/budget",
    response_model=CloudAccountResponse,
    summary="Set budgets and alert threshold for an org cloud account",
)
async def set_org_account_budget(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    body:       SetBudgetRequest = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    svc:        CloudAccountService = Depends(get_cloud_account_service),
):
    _s = body.model_fields_set
    try:
        return svc.set_org_budget(
            user_id, org_id, account_id,
            budget_usd=body.monthly_budget_usd if 'monthly_budget_usd' in _s else ...,
            daily_budget_usd=body.daily_budget_usd if 'daily_budget_usd' in _s else ...,
            alert_threshold_pct=body.alert_threshold_pct if 'alert_threshold_pct' in _s else ...,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── Anomaly config ─────────────────────────────────────────────────────

@router.get(
    "/accounts/{account_id}/anomaly-config",
    summary="Get anomaly detection config for a personal account",
)
async def get_personal_anomaly_config(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.get_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return fo_svc.get_anomaly_config(account_id)


@router.put(
    "/accounts/{account_id}/anomaly-config",
    summary="Set anomaly detection config for a personal account",
)
async def set_personal_anomaly_config(
    account_id: uuid.UUID = Path(...),
    body:       AnomalyConfigRequest = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.get_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return fo_svc.upsert_anomaly_config(account_id, body.threshold_pct, body.lookback_days)


@router.get(
    "/orgs/{org_id}/accounts/{account_id}/anomaly-config",
    summary="Get anomaly detection config for an org account",
)
async def get_org_anomaly_config(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.get_account(user_id, org_id, account_id)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return fo_svc.get_anomaly_config(account_id)


@router.put(
    "/orgs/{org_id}/accounts/{account_id}/anomaly-config",
    summary="Set anomaly detection config for an org account",
)
async def set_org_anomaly_config(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    body:       AnomalyConfigRequest = ...,
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.get_account(user_id, org_id, account_id)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return fo_svc.upsert_anomaly_config(account_id, body.threshold_pct, body.lookback_days)


# ── Tag attribution ────────────────────────────────────────────────────

@router.get(
    "/accounts/{account_id}/tag-attribution",
    response_model=TagCostBreakdown,
    summary="Cost breakdown by tag key for a personal account",
)
async def personal_tag_attribution(
    account_id: uuid.UUID = Path(...),
    tag_key:    str       = Query(..., description="Tag key to group costs by (e.g. Environment)"),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        acct = ca_svc.get_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        return fo_svc.get_tag_attribution(acct, tag_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get(
    "/orgs/{org_id}/accounts/{account_id}/tag-attribution",
    response_model=TagCostBreakdown,
    summary="Cost breakdown by tag key for an org account",
)
async def org_tag_attribution(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    tag_key:    str       = Query(..., description="Tag key to group costs by"),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        acct = ca_svc.get_account(user_id, org_id, account_id)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        return fo_svc.get_tag_attribution(acct, tag_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── Cross-account aggregation ──────────────────────────────────────────

@router.get(
    "/orgs/{org_id}/aggregate",
    response_model=OrgCostAggregate,
    summary="Aggregate cost summary across all accounts in an org",
)
async def org_cost_aggregate(
    org_id:  uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    ca_svc:  CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:  FinOpsService       = Depends(get_finops_service),
):
    try:
        ca_svc.list_accounts(user_id, org_id)   # permission check
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return fo_svc.get_org_aggregate(org_id)


# ── TTL violations ─────────────────────────────────────────────────────

@router.get(
    "/accounts/{account_id}/ttl-violations",
    response_model=list[TTLViolation],
    summary="Scan for resources that exceed TTL policies",
)
async def personal_ttl_violations(
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        acct = ca_svc.get_personal_account(user_id, account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return fo_svc.get_ttl_violations(acct)


@router.get(
    "/orgs/{org_id}/accounts/{account_id}/ttl-violations",
    response_model=list[TTLViolation],
    summary="Scan for resources that exceed TTL policies",
)
async def org_ttl_violations(
    org_id:     uuid.UUID = Path(...),
    account_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    ca_svc:     CloudAccountService = Depends(get_cloud_account_service),
    fo_svc:     FinOpsService       = Depends(get_finops_service),
):
    try:
        acct = ca_svc.get_account(user_id, org_id, account_id)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return fo_svc.get_ttl_violations(acct)
