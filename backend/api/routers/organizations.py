from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter as OrgRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session as DBSession

from backend.api.auth.jwt import get_current_user_id
from backend.api.models.user import OrgRole
from backend.api.services.organizations import OrgService

logger = logging.getLogger(__name__)
 
org_router = OrgRouter(prefix="/api/v1/organizations", tags=["organizations"])

from backend.api.deps import get_org_service  # noqa: E402
 
 
class OrgCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    slug: str = Field(..., pattern=r"^[a-z0-9\-]{2,64}$")
 
 
class InviteRequest(BaseModel):
    email: str
    role:  OrgRole = OrgRole.MEMBER
 
 
class OrgResponse(BaseModel):
    id:         uuid.UUID
    name:       str
    slug:       str
    vault_name: Optional[str]
    created_at: datetime
 
 
class MemberResponse(BaseModel):
    user_id:  uuid.UUID
    email:    str
    role:     OrgRole
    joined_at: datetime
 
 
@org_router.get("/", response_model=list[OrgResponse])
async def list_my_organizations(
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     OrgService = Depends(get_org_service),
):
    """List all organizations the current user belongs to."""
    orgs = svc.list_orgs_for_user(user_id)
    return [
        OrgResponse(id=o.id, name=o.name, slug=o.slug, vault_name=o.vault_name, created_at=o.created_at)
        for o in orgs
    ]


@org_router.get("/{org_id}", response_model=OrgResponse)
async def get_organization(
    org_id:  uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     OrgService = Depends(get_org_service),
):
    try:
        org = svc.get_org(user_id, org_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return OrgResponse(id=org.id, name=org.name, slug=org.slug, vault_name=org.vault_name, created_at=org.created_at)


@org_router.get("/{org_id}/members", response_model=list[MemberResponse])
async def list_members(
    org_id:  uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     OrgService = Depends(get_org_service),
):
    try:
        members = svc.list_members(user_id, org_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return [MemberResponse(**m) for m in members]


@org_router.post("/", response_model=OrgResponse, status_code=status.HTTP_201_CREATED)
async def create_organization(
    body:    OrgCreateRequest = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     OrgService = Depends(get_org_service),
):
    try:
        org = svc.create_org(user_id, body.name, body.slug)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return OrgResponse(
        id=org.id, name=org.name, slug=org.slug,
        vault_name=org.vault_name, created_at=org.created_at,
    )
 
 
@org_router.post("/{org_id}/members", status_code=status.HTTP_201_CREATED)
async def invite_member(
    org_id:  uuid.UUID    = Path(...),
    body:    InviteRequest = ...,
    user_id: uuid.UUID    = Depends(get_current_user_id),
    svc:     OrgService   = Depends(get_org_service),
):
    try:
        svc.invite_member(user_id, org_id, body.email, body.role)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "invited"}
 
 
@org_router.delete("/{org_id}/members/{target_user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    org_id:         uuid.UUID = Path(...),
    target_user_id: uuid.UUID = Path(...),
    user_id:        uuid.UUID = Depends(get_current_user_id),
    svc:            OrgService = Depends(get_org_service),
):
    try:
        svc.remove_member(user_id, org_id, target_user_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
 
 
@org_router.patch("/{org_id}/members/{target_user_id}/role")
async def change_role(
    org_id:         uuid.UUID = Path(...),
    target_user_id: uuid.UUID = Path(...),
    role:           OrgRole   = ...,
    user_id:        uuid.UUID = Depends(get_current_user_id),
    svc:            OrgService = Depends(get_org_service),
):
    try:
        svc.change_member_role(user_id, org_id, target_user_id, role)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"status": "updated"}