from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field

from backend.api.auth.jwt import get_current_user_id
from backend.api.deps import get_credential_service
from backend.api.services.credentials import CredentialRequest, CredentialService
 
router = APIRouter(prefix="/api/v1/credentials", tags=["credentials"])
 
 
class CredentialCreateRequest(BaseModel):
    name:            str = Field(..., pattern=r"^[a-z0-9\-]{3,64}$")
    value:           str = Field(..., min_length=1)
    credential_type: str = Field(default="generic")
 
 
class CredentialMetaResponse(BaseModel):
    name:            str
    credential_type: str
    created_on:      Optional[str]
    updated_on:      Optional[str]
    enabled:         bool
 
 
class RotateRequest(BaseModel):
    new_value: str = Field(..., min_length=1)
 
 
@router.post("/orgs/{org_id}", status_code=status.HTTP_201_CREATED)
async def create_org_credential(
    org_id:  uuid.UUID = Path(...),
    body:    CredentialCreateRequest = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CredentialService = Depends(get_credential_service),
):
    """Store a credential for an organization. Requires admin role."""
    try:
        svc.set_org_credential(
            user_id, org_id,
            CredentialRequest(body.name, body.value, body.credential_type),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"status": "created", "name": body.name}
 
 
@router.get("/orgs/{org_id}", response_model=list[CredentialMetaResponse])
async def list_org_credentials(
    org_id:  uuid.UUID = Path(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CredentialService = Depends(get_credential_service),
):
    """List credential names for an org. Both admins and members can call this."""
    try:
        creds = svc.list_org_credentials(user_id, org_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return [CredentialMetaResponse(**vars(c)) for c in creds]
 
 
@router.delete("/orgs/{org_id}/{secret_name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_org_credential(
    org_id:      uuid.UUID = Path(...),
    secret_name: str       = Path(...),
    user_id:     uuid.UUID = Depends(get_current_user_id),
    svc:         CredentialService = Depends(get_credential_service),
):
    """Delete a credential. Requires admin role."""
    try:
        svc.delete_org_credential(user_id, org_id, secret_name)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
 
 
@router.post("/orgs/{org_id}/{secret_name}/rotate", status_code=status.HTTP_200_OK)
async def rotate_org_credential(
    org_id:      uuid.UUID    = Path(...),
    secret_name: str          = Path(...),
    body:        RotateRequest = ...,
    user_id:     uuid.UUID    = Depends(get_current_user_id),
    svc:         CredentialService = Depends(get_credential_service),
):
    """Rotate a credential value. Azure keeps old versions for audit trail."""
    try:
        svc.rotate_org_credential(user_id, org_id, secret_name, body.new_value)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"status": "rotated", "name": secret_name}
 
 
@router.post("/personal", status_code=status.HTTP_201_CREATED)
async def create_personal_credential(
    body:    CredentialCreateRequest = ...,
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CredentialService = Depends(get_credential_service),
):
    """Store a personal credential for a solo user."""
    svc.set_personal_credential(
        user_id,
        CredentialRequest(body.name, body.value, body.credential_type),
    )
    return {"status": "created", "name": body.name}
 
 
@router.get("/personal", response_model=list[CredentialMetaResponse])
async def list_personal_credentials(
    user_id: uuid.UUID = Depends(get_current_user_id),
    svc:     CredentialService = Depends(get_credential_service),
):
    creds = svc.list_personal_credentials(user_id)
    return [CredentialMetaResponse(**vars(c)) for c in creds]
 
 
@router.delete("/personal/{secret_name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_personal_credential(
    secret_name: str       = Path(...),
    user_id:     uuid.UUID = Depends(get_current_user_id),
    svc:         CredentialService = Depends(get_credential_service),
):
    svc.delete_personal_credential(user_id, secret_name)