"""Pydantic schemas for policy API validation."""

from pydantic import BaseModel, Field
from datetime import datetime
from typing import Optional, List


class PolicyBase(BaseModel):
    """Base schema with common policy fields."""
    name: str = Field(..., min_length=1, max_length=255)
    description: str = Field(..., min_length=10)
    provider: str = Field(..., pattern="^(aws|azure|gcp)$")
    tags: Optional[str] = None


class PolicyCreate(PolicyBase):
    """Schema for creating a new policy."""
    rego_code: str = Field(..., min_length=1, description="Rego policy code")
    org_id: str = Field(..., description="Organization ID")


class PolicyUpdate(BaseModel):
    """Schema for updating a policy."""
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, min_length=10)
    rego_code: Optional[str] = Field(None, min_length=1)
    enabled: Optional[bool] = None
    tags: Optional[str] = None


class PolicyGenerateRequest(BaseModel):
    """Schema for generating a policy with LLM."""
    description: str = Field(..., min_length=20, description="Detailed policy description")
    provider: str = Field(..., pattern="^(aws|azure|gcp)$")
    org_id: str = Field(..., description="Organization ID")
    name: Optional[str] = Field(None, description="Optional policy name")


class PolicyResponse(PolicyBase):
    """Schema for returning policy info (without code)."""
    id: str
    blob_path: str
    blob_version: Optional[str] = None
    enabled: bool
    version: int
    created_by: str
    created_at: datetime
    updated_at: datetime
    download_url: Optional[str] = None

    class Config:
        from_attributes = True


class PolicyDetailResponse(PolicyResponse):
    """Extended response with Rego code included."""
    rego_code: str


class PolicyListResponse(BaseModel):
    """Schema for listing policies."""
    total: int
    policies: List[PolicyResponse]


class PolicyApprovalRequest(BaseModel):
    """Schema for approving/rejecting a generated policy."""
    approved: bool
    feedback: Optional[str] = None


class PolicyValidationResult(BaseModel):
    """Schema for policy validation results."""
    valid: bool
    errors: List[str] = []
    warnings: List[str] = []
