"""Pydantic schemas for policy API validation."""

from pydantic import BaseModel, Field
from datetime import datetime
from typing import Optional, List


class PolicyBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: str = Field(..., min_length=10)
    provider: str = Field(..., pattern="^(aws|azure|gcp)$")
    tags: Optional[str] = None


class PolicyCreate(PolicyBase):
    rego_code: str = Field(..., min_length=1)
    org_id: str
    created_by: Optional[str] = None
    # True when an org-admin creates the policy and wants it immediately org-adopted
    is_admin: bool = False


class PolicyUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, min_length=10)
    rego_code: Optional[str] = Field(None, min_length=1)
    enabled: Optional[bool] = None
    tags: Optional[str] = None


class PolicyGenerateRequest(BaseModel):
    description: str = Field(..., min_length=20)
    provider: str = Field(..., pattern="^(aws|azure|gcp)$")
    org_id: str
    name: Optional[str] = None


class PolicyResponse(PolicyBase):
    id: str
    blob_path: str
    blob_version: Optional[str] = None
    enabled: bool
    version: int
    scope: str
    adoption_status: str
    created_by: str
    created_at: datetime
    updated_at: datetime
    download_url: Optional[str] = None

    class Config:
        from_attributes = True


class PolicyDetailResponse(PolicyResponse):
    rego_code: str


class PolicyListResponse(BaseModel):
    total: int
    policies: List[PolicyResponse]


class PolicyValidateRequest(BaseModel):
    rego_code: str = Field(..., min_length=1)


class PolicyValidationResult(BaseModel):
    valid: bool
    errors: List[str] = []
    warnings: List[str] = []


# ── Adoption schemas ──────────────────────────────────────────────────────────

class PolicyAdoptionRequestCreate(BaseModel):
    requester_id: str
    requester_email: str
    org_id: str


class PolicyAdoptionReviewRequest(BaseModel):
    approved: bool
    admin_note: Optional[str] = None
    reviewer_id: str
    reviewer_email: str
    org_policy_mode: Optional[str] = Field(None, pattern="^(mandatory|optional)$")


class PolicyOrgAdoptRequest(BaseModel):
    org_policy_mode: Optional[str] = Field(None, pattern="^(mandatory|optional)$")


class PolicyAdoptionRequestResponse(BaseModel):
    id: str
    policy_id: str
    policy_name: str
    requester_id: str
    requester_email: str
    org_id: str
    status: str
    admin_note: Optional[str] = None
    created_at: datetime
    reviewed_at: Optional[datetime] = None
    reviewed_by: Optional[str] = None
    member_acknowledged: bool

    class Config:
        from_attributes = True
