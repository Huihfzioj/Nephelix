"""Persistence for pipeline runs — database row + artifact blob storage.

The pipeline router keeps a live in-memory store (`_runs`) for fast polling,
but every run is ALSO mirrored into the `pipeline_runs` table so the
dashboard survives a restart and can show history.  Generated artifacts
(Dockerfiles, K8s manifests, Terraform) are uploaded to Azure Blob Storage
the same way policy files are.

All functions here open their own short-lived `SessionLocal()` because they
run inside FastAPI BackgroundTasks (no request-scoped `db` dependency), and
they swallow their own errors: persistence is best-effort and must never
crash a pipeline run.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from backend.api.db.session import SessionLocal
from backend.api.db.models import PipelineRun
from backend.api.services.azure_blob_service import blob_service

logger = logging.getLogger(__name__)

# Coarse progress percentage per pipeline stage, so the dashboard's progress
# bar advances as the run moves through nodes.  Unknown stages leave progress
# unchanged.  Terminal statuses override these (completed → 100, failed → 0).
_STAGE_PROGRESS: dict[str, int] = {
    "queued": 5,
    "setup_sandbox": 10,
    "code_intelligence": 25,
    "source_security_scan": 35,
    # Extraction-review gate — verify code_intelligence facts before proposal.
    "extraction_approval": 40,
    "architecture_proposer": 45,
    "architecture_approval": 50,
    "artifact_generator": 60,
    "iac_generator": 75,
    "iac_security_scan": 80,
    "security_compliance": 85,
    # FinOps now runs BEFORE the approval gate (cost report informs the
    # deploy decision), so it sits below human_approval on the progress bar.
    "finops": 88,
    "human_approval": 92,
    # Post-approval: observability applies the Terraform and observes.
    "observability": 97,
    "done": 100,
}

# Terminal statuses → completed_at gets stamped.
_TERMINAL = {"completed", "failed", "blocked"}


def _repo_name(repo_url: str) -> str:
    name = (repo_url or "").rstrip("/").split("/")[-1]
    return name[:-4] if name.endswith(".git") else (name or repo_url or "unknown")


def create_pipeline_run(
    run_id: str,
    repo_url: str,
    cloud_provider: str = "aws",
    user_id: str = "api_user",
    org_id: Optional[str] = None,
) -> None:
    """Insert the run row the moment its id is minted (idempotent)."""
    db = SessionLocal()
    try:
        if db.get(PipelineRun, run_id) is not None:
            return
        db.add(PipelineRun(
            id=run_id,
            repo_url=repo_url,
            repository_name=_repo_name(repo_url),
            cloud_provider=cloud_provider or "aws",
            user_id=user_id or "api_user",
            org_id=org_id,
            status="pending",
            stage="queued",
            progress=_STAGE_PROGRESS["queued"],
        ))
        db.commit()
        logger.info("[pipeline-db] run %s persisted (repo=%s)", run_id, repo_url)
    except Exception as exc:
        db.rollback()
        logger.warning("[pipeline-db] failed to create run %s: %s", run_id, exc)
    finally:
        db.close()


def update_pipeline_run(
    run_id: str,
    *,
    status: Optional[str] = None,
    stage: Optional[str] = None,
    error: Optional[str] = None,
    cost_estimate: Optional[float] = None,
    deployment_status: Optional[str] = None,
    state_backend_ref: Optional[str] = None,
    deployment_error: Optional[str] = None,
    deployment_outputs: Optional[str] = None,
) -> None:
    """Update lifecycle fields on the run row (best-effort).

    For `state_backend_ref` / `deployment_error`, pass an empty string to CLEAR
    the column (None means 'leave unchanged')."""
    db = SessionLocal()
    try:
        row = db.get(PipelineRun, run_id)
        if row is None:
            return
        if deployment_status is not None:
            row.deployment_status = deployment_status
        if state_backend_ref is not None:
            row.state_backend_ref = state_backend_ref or None
        if deployment_error is not None:
            row.deployment_error = deployment_error or None
        if deployment_outputs is not None:
            row.deployment_outputs = deployment_outputs or None
        if status is not None:
            row.status = status
            if status in _TERMINAL:
                row.completed_at = datetime.utcnow()
        if stage is not None:
            row.stage = stage
            if stage in _STAGE_PROGRESS:
                # Progress only advances; a re-emitted earlier node shouldn't
                # rewind the bar.
                row.progress = max(row.progress or 0, _STAGE_PROGRESS[stage])
        if status == "completed":
            row.progress = 100
        elif status == "failed":
            row.error = error or row.error
        if error is not None:
            row.error = error
        if cost_estimate is not None:
            row.cost_estimate = cost_estimate
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("[pipeline-db] failed to update run %s: %s", run_id, exc)
    finally:
        db.close()


def _flatten_artifacts(iac_output: Any) -> dict[str, str]:
    """Turn an IaCOutput into a flat {rel_path: content} map for upload."""
    files: dict[str, str] = {}
    if iac_output is None:
        return files

    def _safe(name: str) -> str:
        return "".join(c if (c.isalnum() or c in "-_.") else "-" for c in str(name)) or "file"

    # One Dockerfile per service → dockerfiles/<service>/Dockerfile
    for svc, content in (getattr(iac_output, "dockerfiles", None) or {}).items():
        if content:
            files[f"dockerfiles/{_safe(svc)}/Dockerfile"] = content
    # Back-compat single Dockerfile (only if no per-service ones were emitted).
    if not files and getattr(iac_output, "dockerfile", ""):
        files["Dockerfile"] = iac_output.dockerfile

    for fname, content in (getattr(iac_output, "k8s_manifests", None) or {}).items():
        if content:
            files[f"k8s/{_safe(fname)}"] = content

    for fname, content in (getattr(iac_output, "terraform_files", None) or {}).items():
        if content:
            files[f"terraform/{_safe(fname)}"] = content
    # Fall back to the concatenated script if the multi-file project is empty.
    if not any(k.startswith("terraform/") for k in files) and \
            getattr(iac_output, "terraform_script", ""):
        files["terraform/main.tf"] = iac_output.terraform_script

    for fname, content in (getattr(iac_output, "helm_chart", None) or {}).items():
        if content:
            files[f"helm/{_safe(fname)}"] = content

    return files


def persist_run_artifacts(run_id: str, iac_output: Any) -> None:
    """Upload a run's generated artifacts to blob storage and record the
    blob prefix + count on the run row.  No-op when there's nothing to save
    or blob storage isn't configured."""
    files = _flatten_artifacts(iac_output)
    if not files:
        logger.info("[pipeline-db] run %s — no artifacts to persist", run_id)
        return

    if getattr(blob_service, "client", None) is None:
        logger.warning(
            "[pipeline-db] run %s — blob storage not configured; "
            "skipping artifact upload", run_id,
        )
        return

    try:
        prefix, count = blob_service.upload_run_artifacts(run_id, files)
    except Exception as exc:
        logger.error("[pipeline-db] run %s — artifact upload failed: %s", run_id, exc)
        return

    db = SessionLocal()
    try:
        row = db.get(PipelineRun, run_id)
        if row is not None:
            row.artifacts_blob_prefix = prefix
            row.artifact_count = count
            db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("[pipeline-db] failed to record artifacts for %s: %s", run_id, exc)
    finally:
        db.close()
