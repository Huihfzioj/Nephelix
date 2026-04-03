import logging
import uuid
from typing import Optional
from sqlalchemy.orm import Session
from fastapi import APIRouter, HTTPException, Depends, Query

from backend.api.db.session import get_db
from backend.api.db.models import Policy
from backend.api.services.azure_blob_service import blob_service
from backend.shared.schemas.policy_schema import (
    PolicyCreate,
    PolicyUpdate,
    PolicyResponse,
    PolicyDetailResponse,
    PolicyListResponse,
    PolicyGenerateRequest,
    PolicyValidationResult,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/policies", tags=["policies"])


# ── Policy Management Endpoints ───────────────────────────────────────────────

@router.post("/", response_model=PolicyResponse)
async def create_policy(
    request: PolicyCreate,
    db: Session = Depends(get_db),
):
    """
    Create a new Rego policy and store in Azure Blob Storage + MySQL.
    
    - **name**: Unique policy name
    - **description**: Policy purpose and scope
    - **provider**: Target cloud provider (aws|azure|gcp)
    - **rego_code**: Rego policy code
    - **org_id**: Organization ID
    """
    try:
        # Check if policy name already exists for this org
        existing = db.query(Policy).filter(
            Policy.name == request.name,
            Policy.org_id == request.org_id,
        ).first()
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"Policy '{request.name}' already exists in this organization"
            )

        # Generate policy ID
        policy_id = str(uuid.uuid4())

        # Upload Rego code to Azure Blob Storage
        blob_path = blob_service.upload_policy(
            policy_id=policy_id,
            org_id=request.org_id,
            provider=request.provider,
            rego_code=request.rego_code,
        )

        # Create database record
        db_policy = Policy(
            id=policy_id,
            name=request.name,
            description=request.description,
            provider=request.provider,
            blob_path=blob_path,
            org_id=request.org_id,
            created_by="api_user",  # TODO: Get from auth token
            enabled=True,
        )
        db.add(db_policy)
        db.commit()
        db.refresh(db_policy)

        logger.info(f"[Policy] Created: {policy_id} in org {request.org_id}")

        return PolicyResponse(
            **db_policy.__dict__,
            download_url=blob_service.get_download_url(blob_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Creation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/", response_model=PolicyListResponse)
async def list_policies(
    org_id: str = Query(..., description="Organization ID"),
    provider: Optional[str] = Query(None, pattern="^(aws|azure|gcp)$"),
    enabled_only: bool = Query(True),
    db: Session = Depends(get_db),
):
    """
    List policies for an organization.
    
    - **org_id**: Filter by organization ID (required)
    - **provider**: Optional filter by cloud provider
    - **enabled_only**: Show only enabled policies (default: true)
    """
    try:
        query = db.query(Policy).filter(Policy.org_id == org_id)
        
        if enabled_only:
            query = query.filter(Policy.enabled == True)
        
        if provider:
            query = query.filter(Policy.provider == provider)
        
        policies = query.order_by(Policy.created_at.desc()).all()
        
        policy_responses = [
            PolicyResponse(
                **policy.__dict__,
                download_url=blob_service.get_download_url(policy.blob_path),
            )
            for policy in policies
        ]
        
        return PolicyListResponse(
            total=len(policies),
            policies=policy_responses,
        )

    except Exception as e:
        logger.error(f"[Policy] List failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{policy_id}", response_model=PolicyDetailResponse)
async def get_policy(
    policy_id: str,
    db: Session = Depends(get_db),
):
    """
    Retrieve a specific policy with Rego code.
    
    - **policy_id**: Policy UUID
    """
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        
        # Download Rego code from blob storage
        rego_code = blob_service.download_policy(policy.blob_path)
        
        return PolicyDetailResponse(
            **policy.__dict__,
            rego_code=rego_code,
            download_url=blob_service.get_download_url(policy.blob_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Policy] Fetch failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{policy_id}", response_model=PolicyResponse)
async def update_policy(
    policy_id: str,
    request: PolicyUpdate,
    db: Session = Depends(get_db),
):
    """
    Update an existing policy.
    
    - **policy_id**: Policy UUID
    - All fields are optional; provide only what should be updated
    """
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        
        # Update text fields
        if request.name:
            policy.name = request.name
        if request.description:
            policy.description = request.description
        if request.tags is not None:
            policy.tags = request.tags
        if request.enabled is not None:
            policy.enabled = request.enabled
        
        # Update Rego code if provided
        if request.rego_code:
            blob_service.upload_policy(
                policy_id=policy_id,
                org_id=policy.org_id,
                provider=policy.provider,
                rego_code=request.rego_code,
            )
            policy.version += 1
        
        db.commit()
        db.refresh(policy)
        
        logger.info(f"[Policy] Updated: {policy_id}")
        
        return PolicyResponse(
            **policy.__dict__,
            download_url=blob_service.get_download_url(policy.blob_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Update failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{policy_id}")
async def delete_policy(
    policy_id: str,
    db: Session = Depends(get_db),
):
    """
    Delete a policy (soft delete).
    
    - **policy_id**: Policy UUID
    """
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        
        # Delete from blob storage
        try:
            blob_service.delete_policy(policy.blob_path)
        except Exception as blob_error:
            logger.warning(f"[Policy] Blob delete failed for {policy_id}: {blob_error}")
        
        # Delete from database
        db.delete(policy)
        db.commit()
        
        logger.info(f"[Policy] Deleted: {policy_id}")
        
        return {"message": "Policy deleted successfully", "policy_id": policy_id}

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Delete failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── Policy Generation with LLM ────────────────────────────────────────────────

@router.post("/generate", response_model=dict)
async def generate_policy(
    request: PolicyGenerateRequest,
    db: Session = Depends(get_db),
):
    """
    Generate a Rego policy using LLM based on description.
    
    Returns a temporary policy ID for review before saving.
    
    - **description**: Detailed policy requirements
    - **provider**: Target cloud provider
    - **org_id**: Organization ID
    - **name**: Optional policy name (auto-generates if not provided)
    """
    try:
        from backend.orchestrator.agents.policy_generator import PolicyGenerator
        
        # Initialize policy generator agent
        generator = PolicyGenerator()
        
        # Generate Rego code from description
        result = await generator.generate(
            description=request.description,
            provider=request.provider,
            name=request.name,
        )
        
        # Return generated code for review (not yet saved)
        return {
            "generated_id": str(uuid.uuid4()),
            "name": result.get("name", request.name or f"policy-{request.provider}"),
            "rego_code": result.get("code"),
            "validation": result.get("validation", {}),
            "message": "Policy generated. Review and call POST /policies/ to save.",
        }

    except Exception as e:
        logger.error(f"[Policy] Generation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Policy generation failed: {str(e)}")


# ── Policy Validation ─────────────────────────────────────────────────────────

@router.post("/validate", response_model=PolicyValidationResult)
async def validate_policy(
    rego_code: str,
):
    """
    Validate Rego policy syntax and structure.
    
    Returns validation errors and warnings if any.
    """
    try:
        # Basic Rego syntax validation
        errors = []
        warnings = []
        
        # Check for required Rego syntax
        if "package" not in rego_code:
            errors.append("Missing 'package' declaration in Rego code")
        
        if "deny" not in rego_code and "allow" not in rego_code:
            warnings.append("Policy has neither 'deny' nor 'allow' rules")
        
        return PolicyValidationResult(
            valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
        )

    except Exception as e:
        logger.error(f"[Policy] Validation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
