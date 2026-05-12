import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime
from typing import Optional
from sqlalchemy.orm import Session
from fastapi import APIRouter, HTTPException, Depends, Query

from backend.api.db.session import get_db
from backend.api.db.models import Policy, PolicyAdoptionRequest
from backend.api.services.azure_blob_service import blob_service
from backend.shared.schemas.policy_schema import (
    PolicyCreate,
    PolicyUpdate,
    PolicyResponse,
    PolicyDetailResponse,
    PolicyListResponse,
    PolicyGenerateRequest,
    PolicyValidationResult,
    PolicyAdoptionRequestCreate,
    PolicyAdoptionRequestResponse,
    PolicyAdoptionReviewRequest,
    PolicyOrgAdoptRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/policies", tags=["policies"])
# ── Tag helpers ──────────────────────────────────────────────────────────────

def _parse_tags(raw: Optional[str]) -> dict[str, str]:
    if not raw:
        return {}
    tags: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            key, value = item.split(":", 1)
            tags[key.strip()] = value.strip()
        else:
            tags[item] = ""
    return tags


def _serialize_tags(tags: dict[str, str]) -> str:
    return ",".join(
        f"{key}:{value}" if value != "" else key
        for key, value in tags.items()
    )


def _apply_org_policy_mode(raw: Optional[str], mode: str) -> str:
    tags = _parse_tags(raw)
    if mode == "mandatory":
        tags["mandatory"] = "true"
        tags["canDisable"] = "false"
    elif mode == "optional":
        tags["mandatory"] = "false"
        tags["canDisable"] = "true"
    return _serialize_tags(tags)


def _clear_org_policy_mode(raw: Optional[str]) -> str:
    tags = _parse_tags(raw)
    for key in ("mandatory", "canDisable", "required", "disableable"):
        tags.pop(key, None)
    return _serialize_tags(tags)



# ── OPA binary detection ──────────────────────────────────────────────────────

_OPA_BIN: Optional[str] = (
    os.environ.get("OPA_BIN")
    or (r"C:\opa\opa.exe" if os.path.isfile(r"C:\opa\opa.exe") else None)
    or shutil.which("opa")
    or shutil.which("opa.exe")
)

logging.getLogger(__name__).info(
    "[Policy] OPA binary: %s", _OPA_BIN or "NOT FOUND — string fallback active"
)

# ── Helpers ───────────────────────────────────────────────────────────────────

def _safe_download_url(blob_path: str) -> Optional[str]:
    try:
        return blob_service.get_download_url(blob_path)
    except Exception:
        return None


def _rego_version_flag(rego_code: str) -> str:
    return "--v1-compatible" if "import rego.v1" in rego_code else "--v0-compatible"


def _format_opa_errors(raw: str, tmp_path: Optional[str]) -> list[str]:
    messages: list[str] = []
    try:
        data = json.loads(raw)
        for err in data.get("errors", []):
            msg = err.get("message", "unknown error")
            loc = err.get("location", {})
            row = loc.get("row")
            col = loc.get("col")
            if row is not None:
                messages.append(f"Line {row}, col {col}: {msg}")
            else:
                messages.append(msg)
    except (json.JSONDecodeError, AttributeError):
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            if tmp_path:
                line = line.replace(tmp_path, "<policy>")
            messages.append(line)

    return messages or ["Rego validation error (no details available)"]


def _require_rules(rego_code: str, errors: list[str]) -> None:
    has_rule = bool(re.search(
        r"^\s*(deny|allow|violation)\s*[\[{]",
        rego_code,
        re.MULTILINE,
    ))
    if not has_rule:
        errors.append(
            "Policy must define at least one rule (deny, allow, or violation) "
            "— a bare package declaration has no effect"
        )


def _opa_validate(rego_code: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    logger.info("[Policy] validate — OPA bin: %s | code length: %d", _OPA_BIN, len(rego_code))

    if not _OPA_BIN:
        logger.warning("[Policy] OPA not found — string fallback")
        _string_validate(rego_code, errors, warnings)
        warnings.append(
            "OPA not installed — only basic checks were run. "
            "Install OPA for full syntax validation."
        )
        return errors, warnings

    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".rego", delete=False, encoding="utf-8"
        ) as f:
            f.write(rego_code)
            tmp_path = f.name

        version_flag = _rego_version_flag(rego_code)

        parse_result = subprocess.run(
            [_OPA_BIN, "parse", version_flag, tmp_path],
            capture_output=True, text=True, timeout=15,
        )
        if parse_result.returncode != 0:
            raw = (parse_result.stderr or parse_result.stdout).strip()
            errors.extend(_format_opa_errors(raw, tmp_path))
            return errors, warnings

        check_result = subprocess.run(
            [_OPA_BIN, "check", version_flag, tmp_path],
            capture_output=True, text=True, timeout=15,
        )
        if check_result.returncode != 0:
            raw = (check_result.stderr or check_result.stdout).strip()
            for msg in _format_opa_errors(raw, tmp_path):
                if "warning" in msg.lower():
                    warnings.append(msg)
                else:
                    errors.append(msg)

        if not errors:
            _require_rules(rego_code, errors)

        logger.info("[Policy] result: %d error(s) %d warning(s)", len(errors), len(warnings))

    except subprocess.TimeoutExpired:
        warnings.append("OPA timed out — validation may be incomplete")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)

    return errors, warnings


def _string_validate(rego_code: str, errors: list[str], warnings: list[str]) -> None:
    if "package " not in rego_code:
        errors.append("Missing 'package' declaration")
    if "deny" not in rego_code and "allow" not in rego_code:
        warnings.append("Policy has neither 'deny' nor 'allow' rules")
    if "input." not in rego_code and "input[" not in rego_code:
        warnings.append("Policy does not reference 'input' — may have no effect")


# ── Policy Management ─────────────────────────────────────────────────────────

@router.post("/", response_model=PolicyResponse)
async def create_policy(
    request: PolicyCreate,
    db: Session = Depends(get_db),
):
    try:
        existing = db.query(Policy).filter(
            Policy.name == request.name,
            Policy.org_id == request.org_id,
        ).first()
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"Policy '{request.name}' already exists in this organization",
            )

        policy_id = str(uuid.uuid4())

        blob_path = blob_service.upload_policy(
            policy_id=policy_id,
            org_id=request.org_id,
            provider=request.provider,
            rego_code=request.rego_code,
        )

        scope           = "org"  if request.is_admin else "user"
        adoption_status = "org_adopted" if request.is_admin else "none"

        try:
            db_policy = Policy(
                id=policy_id,
                name=request.name,
                description=request.description,
                provider=request.provider,
                blob_path=blob_path,
                org_id=request.org_id,
                created_by=request.created_by or "api_user",
                enabled=True,
                scope=scope,
                adoption_status=adoption_status,
            )
            db.add(db_policy)
            db.commit()
            db.refresh(db_policy)
        except Exception as db_err:
            try:
                blob_service.delete_policy(blob_path)
            except Exception:
                logger.error(f"[Policy] Blob rollback also failed: {blob_path}")
            raise db_err

        logger.info(f"[Policy] Created: {policy_id} scope={scope} blob={blob_path}")

        return PolicyResponse(
            **db_policy.__dict__,
            download_url=_safe_download_url(blob_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Creation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/", response_model=PolicyListResponse)
async def list_policies(
    org_id: str = Query(...),
    provider: Optional[str] = Query(None, pattern="^(aws|azure|gcp)$"),
    enabled_only: bool = Query(True),
    created_by: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    try:
        query = db.query(Policy).filter(Policy.org_id == org_id)
        if enabled_only:
            query = query.filter(Policy.enabled == True)
        if provider:
            query = query.filter(Policy.provider == provider)
        if created_by:
            query = query.filter(Policy.created_by == created_by)

        policies = query.order_by(Policy.created_at.desc()).all()

        return PolicyListResponse(
            total=len(policies),
            policies=[
                PolicyResponse(**p.__dict__, download_url=_safe_download_url(p.blob_path))
                for p in policies
            ],
        )
    except Exception as e:
        logger.error(f"[Policy] List failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── Adoption endpoints (must be BEFORE /{policy_id} to avoid path conflicts) ──

@router.get("/adoption-requests", response_model=list[PolicyAdoptionRequestResponse])
async def list_adoption_requests(
    org_id: str = Query(...),
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Admin: list adoption requests for the org."""
    try:
        query = db.query(PolicyAdoptionRequest).filter(
            PolicyAdoptionRequest.org_id == org_id
        )
        if status:
            query = query.filter(PolicyAdoptionRequest.status == status)
        else:
            query = query.filter(PolicyAdoptionRequest.status == "pending")
        return query.order_by(PolicyAdoptionRequest.created_at.desc()).all()
    except Exception as e:
        logger.error(f"[Policy] List adoption requests failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/my-adoption-requests", response_model=list[PolicyAdoptionRequestResponse])
async def my_adoption_requests(
    requester_id: str = Query(...),
    org_id: str = Query(...),
    db: Session = Depends(get_db),
):
    """Member: list own adoption requests (all statuses)."""
    try:
        return (
            db.query(PolicyAdoptionRequest)
            .filter(
                PolicyAdoptionRequest.requester_id == requester_id,
                PolicyAdoptionRequest.org_id == org_id,
            )
            .order_by(PolicyAdoptionRequest.created_at.desc())
            .all()
        )
    except Exception as e:
        logger.error(f"[Policy] My adoption requests failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post(
    "/adoption-requests/{request_id}/review",
    response_model=PolicyAdoptionRequestResponse,
)
async def review_adoption_request(
    request_id: str,
    body: PolicyAdoptionReviewRequest,
    db: Session = Depends(get_db),
):
    """Admin: approve or reject an adoption request."""
    try:
        req = db.query(PolicyAdoptionRequest).filter(
            PolicyAdoptionRequest.id == request_id
        ).first()
        if not req:
            raise HTTPException(status_code=404, detail="Adoption request not found")
        if req.status != "pending":
            raise HTTPException(status_code=409, detail="Request already reviewed")

        policy = db.query(Policy).filter(Policy.id == req.policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")

        req.status      = "approved" if body.approved else "rejected"
        req.admin_note  = body.admin_note
        req.reviewed_at = datetime.utcnow()
        req.reviewed_by = body.reviewer_email

        if body.approved:
            policy.scope           = "org"
            policy.adoption_status = "org_adopted"
            if body.org_policy_mode:
                policy.tags = _apply_org_policy_mode(policy.tags, body.org_policy_mode)
        else:
            policy.adoption_status = "rejected"

        db.commit()
        db.refresh(req)

        logger.info(
            "[Policy] Adoption request %s %s by %s",
            request_id, req.status, body.reviewer_email,
        )
        return req

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Review adoption request failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{policy_id}/adopt-org", response_model=PolicyResponse)
async def adopt_org_policy(
    policy_id: str,
    body: PolicyOrgAdoptRequest,
    db: Session = Depends(get_db),
):
    """Admin: adopt a policy directly for the org (no pending request)."""
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        if policy.adoption_status == "org_adopted":
            raise HTTPException(status_code=409, detail="Policy already org-adopted")

        policy.scope = "org"
        policy.adoption_status = "org_adopted"
        org_mode = body.org_policy_mode or "optional"
        policy.tags = _apply_org_policy_mode(policy.tags, org_mode)

        db.commit()
        db.refresh(policy)

        logger.info("[Policy] Direct org adoption: %s", policy_id)
        return PolicyResponse(
            **policy.__dict__,
            download_url=_safe_download_url(policy.blob_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Direct org adoption failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{policy_id}/make-personal", response_model=PolicyResponse)
async def make_policy_personal(
    policy_id: str,
    db: Session = Depends(get_db),
):
    """Admin: convert an org policy into a personal policy (no org adoption)."""
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        if policy.scope != "org" and policy.adoption_status != "org_adopted":
            raise HTTPException(status_code=409, detail="Policy is not org-scoped")

        policy.scope = "user"
        policy.adoption_status = "none"
        policy.tags = _clear_org_policy_mode(policy.tags)

        db.commit()
        db.refresh(policy)

        logger.info("[Policy] Converted to personal: %s", policy_id)
        return PolicyResponse(
            **policy.__dict__,
            download_url=_safe_download_url(policy.blob_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Convert to personal failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{policy_id}/request-adoption", response_model=PolicyAdoptionRequestResponse)
async def request_adoption(
    policy_id: str,
    body: PolicyAdoptionRequestCreate,
    db: Session = Depends(get_db),
):
    """Member: submit an org-adoption request for their policy."""
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        if policy.adoption_status not in ("none", "rejected"):
            raise HTTPException(
                status_code=409,
                detail=f"Policy already has adoption status '{policy.adoption_status}'",
            )

        existing = (
            db.query(PolicyAdoptionRequest)
            .filter(
                PolicyAdoptionRequest.policy_id == policy_id,
                PolicyAdoptionRequest.status == "pending",
            )
            .first()
        )
        if existing:
            raise HTTPException(status_code=409, detail="A pending request already exists")

        req = PolicyAdoptionRequest(
            id=str(uuid.uuid4()),
            policy_id=policy_id,
            policy_name=policy.name,
            requester_id=body.requester_id,
            requester_email=body.requester_email,
            org_id=body.org_id,
            status="pending",
        )
        db.add(req)
        policy.adoption_status = "pending"
        db.commit()
        db.refresh(req)

        logger.info("[Policy] Adoption requested: %s by %s", policy_id, body.requester_email)
        return req

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Request adoption failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{policy_id}/acknowledge-rejection")
async def acknowledge_rejection(
    policy_id: str,
    keep: bool = Query(..., description="True = keep as personal; False = delete"),
    requester_id: str = Query(...),
    db: Session = Depends(get_db),
):
    """Member acknowledges a rejection: optionally deletes the policy."""
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")

        req = (
            db.query(PolicyAdoptionRequest)
            .filter(
                PolicyAdoptionRequest.policy_id == policy_id,
                PolicyAdoptionRequest.requester_id == requester_id,
                PolicyAdoptionRequest.status == "rejected",
            )
            .order_by(PolicyAdoptionRequest.created_at.desc())
            .first()
        )
        if req:
            req.member_acknowledged = True

        if keep:
            policy.adoption_status = "none"
            db.commit()
            return {"message": "Policy kept as personal policy", "policy_id": policy_id}
        else:
            blob_path = policy.blob_path
            db.delete(policy)
            db.commit()
            try:
                blob_service.delete_policy(blob_path)
            except Exception:
                logger.warning("[Policy] Blob delete failed after rejection acknowledgement")
            return {"message": "Policy deleted", "policy_id": policy_id}

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Acknowledge rejection failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── Single-policy CRUD ────────────────────────────────────────────────────────

@router.get("/{policy_id}", response_model=PolicyDetailResponse)
async def get_policy(policy_id: str, db: Session = Depends(get_db)):
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        rego_code = blob_service.download_policy(policy.blob_path)
        return PolicyDetailResponse(
            **policy.__dict__,
            rego_code=rego_code,
            download_url=_safe_download_url(policy.blob_path),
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
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")

        if request.name        is not None: policy.name        = request.name
        if request.description is not None: policy.description = request.description
        if request.tags        is not None: policy.tags        = request.tags
        if request.enabled     is not None: policy.enabled     = request.enabled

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

        return PolicyResponse(
            **policy.__dict__,
            download_url=_safe_download_url(policy.blob_path),
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Update failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{policy_id}")
async def delete_policy(policy_id: str, db: Session = Depends(get_db)):
    try:
        policy = db.query(Policy).filter(Policy.id == policy_id).first()
        if not policy:
            raise HTTPException(status_code=404, detail="Policy not found")
        try:
            blob_service.delete_policy(policy.blob_path)
        except Exception as blob_err:
            logger.warning(f"[Policy] Blob delete failed for {policy_id}: {blob_err}")
        db.delete(policy)
        db.commit()
        return {"message": "Policy deleted successfully", "policy_id": policy_id}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"[Policy] Delete failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── Generation & Validation ───────────────────────────────────────────────────

@router.post("/generate", response_model=dict)
async def generate_policy(
    request: PolicyGenerateRequest,
    db: Session = Depends(get_db),
):
    try:
        from backend.orchestrator.agents.policy_generator import PolicyGenerator
        generator = PolicyGenerator()
        result = await generator.generate(
            description=request.description,
            provider=request.provider,
            name=request.name,
        )
        return {
            "generated_id": str(uuid.uuid4()),
            "name": result.get("name", request.name or f"policy-{request.provider}"),
            "rego_code": result.get("code"),
            "validation": result.get("validation", {}),
            "message": "Policy generated. Review, then POST to /api/v1/policies/ to save.",
        }
    except Exception as e:
        logger.error(f"[Policy] Generation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Policy generation failed: {str(e)}")


@router.post("/validate", response_model=PolicyValidationResult)
async def validate_policy(
    rego_code: str = Query(..., description="Rego policy code to validate"),
):
    try:
        errors, warnings = _opa_validate(rego_code)
        return PolicyValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)
    except Exception as e:
        logger.error(f"[Policy] Validation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
