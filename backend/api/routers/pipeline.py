"""Pipeline orchestration endpoints."""

import asyncio
import logging
from uuid import uuid4

from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.db.session import get_db
from backend.api.db.models import PipelineRun

from backend.shared.schemas.pipeline_state import (
    PipelineState, PipelineConfig, ExternalService, ExternalServiceType,
    ServiceKind,
)
from typing import Optional
from backend.shared.workspace import cleanup_workspace
from backend.api.services.pipeline_persistence import (
    create_pipeline_run,
    update_pipeline_run,
    persist_run_artifacts,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/pipeline", tags=["pipeline"])

# In-memory run store — replace with Redis/PostgreSQL later
_runs: dict[str, dict] = {}


def _comment_suffix(comment: str | None) -> str:
    """' Comment: <text>' when the user left a comment, else ''.

    Keeps the gate-decision error messages clean — no trailing 'Comment:'
    with nothing after it when the user didn't type anything.
    """
    c = (comment or "").strip()
    return f" Comment: {c}" if c else ""


# ── Request / Response models ─────────────────────────────────────────────────

class PipelineRequest(BaseModel):
    repo_url: str
    cloud_provider: str = "aws"
    # IDs of the org's custom OPA policies the user ticked in the wizard to
    # enforce on this run (from GET /api/v1/policies/?org_id=…). Empty = use
    # the org's enabled-by-default policies. Evaluated by the iac_security agent.
    custom_policies: list[str] = Field(default_factory=list)
    # Optional ownership context so the persisted run can be scoped to an
    # org / user on the dashboard.  The wizard may omit these; they default
    # to an unscoped api_user run.
    org_id: str | None = None
    user_id: str | None = None
    # Whether the pipeline should pause after architecture_proposer so the
    # wizard's Step 3 can render the proposed architecture and let the user
    # validate / reject before any IaC is synthesised.  Defaults True
    # because that is the wizard's intended flow; automated / CLI-driven
    # runs that want to skip the gate can pass False.
    require_architecture_approval: bool = True
    # Whether the pipeline should pause after code_intelligence so the user can
    # verify/correct the EXTRACTED facts (services, deps, env vars, external
    # services) before cloud selection + architecture proposal build on them.
    # Defaults True (the wizard's intended flow); CLI/automated runs can skip.
    require_extraction_approval: bool = True


class PipelineRunResponse(BaseModel):
    run_id: str
    status: str
    message: str


class RunStatusResponse(BaseModel):
    run_id: str
    # The repo the run is analysing — exposed so the wizard's per-step views
    # (security scan, IaC viewer, …) don't have to keep the URL in their own
    # state and can resume after a hard refresh purely from the run_id in the URL.
    repo_url: str | None = None
    # status vocabulary:
    #   pending / running / completed / failed / blocked
    #   awaiting_security_approval     — source-security compliance FAILED;
    #                                     paused for the user to override or block
    #   awaiting_extraction_approval   — paused after code_intelligence (verify
    #                                     extracted facts) BEFORE cloud/proposal
    #   awaiting_architecture_approval — paused after architecture_proposer
    #   awaiting_approval               — paused at human_approval gate (post-IaC)
    status: str
    stage: str  # which agent is currently running / last completed
    architecture: dict | None              # legacy summary (kept for back-compat)
    # Full serialised `ArchitectureReport` — services, edges, dependencies,
    # external services, route table, the works.  Step 3 of the wizard
    # renders this verbatim instead of the small summary above.
    architecture_report: dict | None = None
    security_summary: dict | None
    # Source-code security scan findings (from the source_security_scan node).
    # Captured progressively as the pipeline streams so the wizard's Step 2
    # can render them as soon as source_security_scan finishes — without
    # waiting for the whole pipeline to complete and without firing a
    # separate /security-scan/run.  Schema mirrors AuditReport.
    source_audit_report: dict | None = None
    # IaC audit findings (from the iac_security_scan / security_compliance node).
    # Drives Step 5 of the wizard.
    iac_audit_report: dict | None = None
    # The architecture_proposer's frozen DeploymentArchitecture.  Lets
    # Step 3 of the wizard render the locked decisions for user review
    # at the architecture-approval pause.
    proposed_architecture: dict | None = None
    # ── FinOps (cost) outputs ────────────────────────────────────────────
    # Produced by the finops node, which now runs BEFORE the human-approval
    # gate.  `iac_cost_estimate` is the Infracost breakdown of the generated
    # Terraform (projected monthly cost, diff vs last run, budget status,
    # top cost drivers, markdown report); `finops_reports` is best-effort
    # current spend on the user's connected accounts.  The wizard's approval
    # step renders these so the developer can decide whether to deploy.
    iac_cost_estimate: dict | None = None
    finops_reports: list[dict] | None = None
    # Whether the run can still be continued. False for an ORPHANED run — one
    # left non-terminal (awaiting_*/running) by a previous server session whose
    # in-memory checkpoint is gone, so there's no graph state to resume from.
    # Live runs and runs paused on a surviving checkpoint are True.
    resumable: bool = True
    # Persisted artifacts (Dockerfiles/K8s/Terraform) uploaded to blob storage.
    # Lets the UI offer "view artifacts" even when the run can't be resumed.
    artifact_count: int = 0
    artifacts_blob_prefix: str | None = None
    error: str | None


class ServiceEditPayload(BaseModel):
    """Operator edits to a single service's generation-driving fields.
    `name` selects the service; every other field is optional — None
    means "leave the deterministic value untouched"."""
    name: str
    exposed_ports: Optional[list[int]] = None
    start_command: Optional[str] = None
    build_command: Optional[str] = None
    kind: Optional[str] = None          # ServiceKind value, validated on apply


class ExternalServiceEditPayload(BaseModel):
    """Operator-supplied external service (add) — the full desired list
    replaces the report's `external_services` when provided."""
    type: str
    name: str
    subtype: str = ""


class IngressRouteEditPayload(BaseModel):
    """Operator edits to a single ingress route's security posture.
    `path` + `service_name` select the route; tls/auth are optional."""
    path: str
    service_name: str
    tls_enabled: Optional[bool] = None
    auth_required: Optional[bool] = None


class WorkloadProfileEditPayload(BaseModel):
    """Operator edits to a single service's workload sizing.
    `service_name` selects the profile; sizing fields are optional."""
    service_name: str
    recommended_replicas: Optional[int] = None
    recommended_cpu: Optional[str] = None
    recommended_memory: Optional[str] = None


class ReportEdits(BaseModel):
    """Operator edits to the KEY generation-driving fields of the
    architecture report, applied at the approval gate before the tail
    pipeline resumes.  Every field is optional; only provided fields are
    applied (None = unchanged).  See `_apply_report_edits`."""
    # Per-service edits, keyed by service name.
    services: list[ServiceEditPayload] = Field(default_factory=list)
    # Env-var classification — the operator's resolved secret/config
    # split.  When provided, replaces the report lists wholesale; any var
    # now classified is removed from `review_env_vars`.
    secret_env_vars: Optional[list[str]] = None
    config_env_vars: Optional[list[str]] = None
    # External services — full replacement when provided (add/remove).
    external_services: Optional[list[ExternalServiceEditPayload]] = None
    # Per-route ingress security edits (TLS / auth toggles).
    ingress_routes: list[IngressRouteEditPayload] = Field(default_factory=list)
    # Per-service workload sizing edits (replicas / cpu / memory).
    workload_profiles: list[WorkloadProfileEditPayload] = Field(default_factory=list)
    # Managed-vs-external choice per data dependency name:
    #   "managed"  → provision a managed cloud DB; "external" → keep external.
    data_service_modes: Optional[dict[str, str]] = None
    # Report-level scaling knobs.
    min_cpu: Optional[str] = None
    min_memory: Optional[str] = None
    min_replicas: Optional[int] = None
    enable_hpa: Optional[bool] = None
    hpa_min_replicas: Optional[int] = None
    hpa_max_replicas: Optional[int] = None
    hpa_target_cpu_percent: Optional[int] = None
    hpa_target_memory_percent: Optional[int] = None


class ApprovalRequest(BaseModel):
    """Model for approving or rejecting a pipeline at human approval gate."""
    approved: bool
    comment: str = ""
    # raw_value anchors of the `inferred_saas` entries the operator
    # CONFIRMED in the wizard.  On approval these are promoted from the
    # advisory `inferred_saas` list into the deterministic
    # `external_services` list (as managed EXTERNAL_API deps) so the
    # tail pipeline wires their secrets/IAM.  Empty = confirm nothing.
    confirmed_saas: list[str] = Field(default_factory=list)
    # Operator edits to the report's key generation fields, applied on
    # approval (save-on-approve).  None = no edits.
    report_edits: Optional[ReportEdits] = None


# ── Background pipeline runner ────────────────────────────────────────────────

def _capture_finops(run_id: str, get) -> None:
    """Snapshot the finops node's outputs into the in-memory run store and
    persist the headline monthly cost.  `get(key)` reads the node delta.

    Called for the `finops` node, which runs just before the human-approval
    gate — so by the time the wizard renders the gate, the cost estimate and
    any account reports are already available on /status/{run_id}.
    """
    est = get("iac_cost_estimate")
    if est is not None:
        try:
            est_dict = est.model_dump(mode="json") if hasattr(est, "model_dump") else dict(est)
        except Exception as exc:
            logger.warning("[pipeline] run %s — could not serialize iac_cost_estimate: %r",
                           run_id, exc)
            est_dict = None
        if est_dict is not None:
            _runs[run_id]["iac_cost_estimate"] = est_dict
            total = est_dict.get("total_monthly_cost_usd")
            if est_dict.get("available") and total is not None:
                update_pipeline_run(run_id, cost_estimate=float(total))
                logger.info("[pipeline] run %s — projected infra cost: %.2f %s/mo",
                            run_id, float(total), est_dict.get("currency", "USD"))

    reports = get("finops_reports")
    if reports is not None:
        _runs[run_id]["finops_reports"] = reports


def _audit_to_dict(ar):
    if ar is None:
        return None
    return {
        "fixable_findings":   list(ar.fixable_findings),
        "unfixable_findings": list(ar.unfixable_findings),
        "critical_count":     ar.critical_count,
        "high_count":         ar.high_count,
        "compliance_passed":  ar.compliance_passed,
        # Soft scanner failures — the wizard renders these as a banner so a
        # "0 findings" result with an underlying scanner failure doesn't read
        # as "clean repo."
        "scanner_warnings":   list(getattr(ar, "scanner_warnings", []) or []),
    }


def _handle_node_event(run_id: str, node: str, get) -> None:
    """Capture one node's outputs into the in-memory run store for polling.

    `get(key)` reads a field from the node's emitted delta.  Shared by the
    initial run and every resume so the wizard sees the same data regardless
    of which segment of the (single) pipeline produced it.
    """
    _err = get("error")
    if _err:
        logger.error("[pipeline] run %s — node %s reported error: %s", run_id, node, _err)

    if node == "source_security_scan":
        ar = get("source_security_report")
        if ar:
            _runs[run_id]["source_audit_report"] = _audit_to_dict(ar)
            _runs[run_id]["security_summary"] = {
                "compliance_passed": ar.compliance_passed,
                "fixable":           len(ar.fixable_findings),
                "unfixable":         len(ar.unfixable_findings),
                "critical":          ar.critical_count,
                "high":              ar.high_count,
            }
    elif node == "code_intelligence":
        ar = get("architecture_report")
        if ar:
            _runs[run_id]["architecture"] = {
                "primary_language":  ar.primary_language,
                "frameworks":        ar.frameworks,
                "architecture_type": ar.architecture_type.value
                    if hasattr(ar.architecture_type, "value") else str(ar.architecture_type),
                "exposed_ports":     list(ar.exposed_ports),
                "has_dockerfile":    ar.has_dockerfile,
            }
            try:
                _runs[run_id]["architecture_report"] = (
                    ar.model_dump(mode="json") if hasattr(ar, "model_dump") else dict(ar)
                )
            except Exception as exc:
                logger.warning("[pipeline] could not serialize architecture_report: %r", exc)
    elif node == "architecture_proposer":
        pa = get("proposed_architecture")
        if pa:
            try:
                _runs[run_id]["proposed_architecture"] = (
                    pa.model_dump(mode="json") if hasattr(pa, "model_dump") else dict(pa)
                )
            except Exception as exc:
                logger.warning("[pipeline] could not serialize proposed_architecture: %r", exc)
    elif node == "iac_generator":
        # Capture the generated deliverables (Dockerfiles / K8s manifests /
        # Helm chart) live, so the wizard can display them WITHOUT depending on
        # blob storage being configured. Mirrors the IaCOutput maps verbatim.
        io = get("iac_output")
        if io is not None:
            _runs[run_id]["iac_artifacts"] = {
                "dockerfiles":   dict(getattr(io, "dockerfiles", None) or {}),
                "k8s_manifests": dict(getattr(io, "k8s_manifests", None) or {}),
                "helm_chart":    dict(getattr(io, "helm_chart", None) or {}),
            }
    elif node in {"iac_security_scan", "security_compliance"}:
        ar = get("audit_report")
        if ar:
            _runs[run_id]["iac_audit_report"] = _audit_to_dict(ar)
    elif node == "finops":
        _capture_finops(run_id, get)


async def _drive_pipeline(run_id: str, stream_input) -> None:
    """Drive the ONE checkpointed pipeline graph until it ends or pauses.

    `stream_input` is the initial `PipelineState` for a fresh run, or `None`
    to resume from a checkpointed interrupt (after the API has set the
    approval flag via `aupdate_state`).  Pauses are detected from
    `aget_state(cfg).next` — when it points at a gate node, the graph
    interrupted there and is waiting for the user.

    Replaces the old three-runner design (`run_pipeline` /
    `run_tail_pipeline` / `run_post_approval_pipeline`): the checkpointer
    holds the full state across pauses, so we no longer accumulate/merge it
    by hand or hand it to a separate graph.
    """
    from backend.orchestrator.pipeline.graph import (
        build_pipeline, get_checkpointer, pipeline_config,
    )

    cp    = await get_checkpointer()
    graph = build_pipeline(cp)
    cfg   = pipeline_config(run_id)

    try:
        async for event in graph.astream(stream_input, cfg):
            # event is {node_name: delta}; skip langgraph's own sentinels.
            for node, node_output in event.items():
                if node in ("__end__", "__interrupt__"):
                    continue
                _runs[run_id]["stage"] = node
                update_pipeline_run(run_id, stage=node)
                logger.info("[pipeline] run %s — node %s emitted %s",
                            run_id, node, type(node_output).__name__)

                def _get(key: str, _o=node_output):
                    return _o.get(key) if isinstance(_o, dict) else getattr(_o, key, None)

                _handle_node_event(run_id, node, _get)

        # The stream ends either at a gate interrupt or at END.  Inspect the
        # checkpoint to tell which, and read the full persisted state.
        snap = await graph.aget_state(cfg)
        nxt  = set(snap.next or ())
        vals = snap.values or {}

        def _v(key):
            return vals.get(key) if isinstance(vals, dict) else getattr(vals, key, None)

        if "security_approval" in nxt:
            _runs[run_id]["status"] = "awaiting_security_approval"
            update_pipeline_run(run_id, status="awaiting_security_approval")
            logger.info("[pipeline] run %s — PAUSED at security review gate "
                        "(compliance failed)", run_id)
            return

        if "extraction_approval" in nxt:
            _runs[run_id]["status"] = "awaiting_extraction_approval"
            update_pipeline_run(run_id, status="awaiting_extraction_approval")
            logger.info("[pipeline] run %s — PAUSED at extraction review gate", run_id)
            return

        if "architecture_approval" in nxt:
            _runs[run_id]["status"] = "awaiting_architecture_approval"
            update_pipeline_run(run_id, status="awaiting_architecture_approval")
            logger.info("[pipeline] run %s — PAUSED at architecture approval gate", run_id)
            return

        if "human_approval" in nxt:
            _runs[run_id]["status"] = "awaiting_approval"
            update_pipeline_run(run_id, status="awaiting_approval")
            # Artifacts are fully generated by now — persist so they're
            # available while the run waits for the deploy decision.
            persist_run_artifacts(run_id, _v("iac_output"))
            logger.info("[pipeline] run %s — PAUSED at human approval gate", run_id)
            return

        # Finished — derive the terminal status from the persisted state.
        # `blocked` takes precedence: a blocked run carries an error (the
        # reason), but it must read as "blocked", not generic "failed".
        status_val = _v("status")
        err_val    = _v("error")
        if status_val == "blocked":
            final_status = "blocked"
        elif status_val == "failed" or err_val:
            final_status = "failed"
        else:
            final_status = "completed"

        _runs[run_id]["status"] = final_status
        _runs[run_id]["stage"]  = "done"
        if err_val:
            _runs[run_id]["error"] = err_val
        persist_run_artifacts(run_id, _v("iac_output"))
        update_pipeline_run(run_id, status=final_status, stage="done", error=err_val)

    except Exception as e:
        logger.error("[pipeline] run %s failed: %s", run_id, e, exc_info=True)
        _runs[run_id]["status"] = "failed"
        _runs[run_id]["error"]  = str(e)
        update_pipeline_run(run_id, status="failed", error=str(e))

    finally:
        # Don't reap the workspace while paused at a gate — the user is
        # still reviewing, and a resume will need the workspace.
        if _runs[run_id]["status"] not in (
            "awaiting_approval", "awaiting_architecture_approval",
            "awaiting_extraction_approval", "awaiting_security_approval",
        ):
            cleanup_workspace(run_id)


async def run_pipeline(
    run_id: str, repo_url: str, config: PipelineConfig,
    org_id: str = "", user_id: str = "api_user",
):
    """Start a fresh pipeline run — drives the checkpointed graph to its first
    gate pause or to completion."""
    _runs[run_id]["status"] = "running"
    update_pipeline_run(run_id, status="running")
    state = PipelineState(
        run_id=run_id, user_id=user_id or "api_user", org_id=org_id or "",
        repo_url=repo_url, config=config,
    )
    await _drive_pipeline(run_id, state)


async def resume_pipeline(run_id: str, deploying: bool = False) -> None:
    """Resume a checkpointed run after an approval decision was applied via
    `aupdate_state`.  `deploying=True` marks the post-deploy-approval segment."""
    _runs[run_id]["status"] = "deploying" if deploying else "running"
    update_pipeline_run(run_id, status=_runs[run_id]["status"])
    await _drive_pipeline(run_id, None)


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/run", response_model=PipelineRunResponse)
async def start_pipeline(
    request: PipelineRequest,
    background_tasks: BackgroundTasks,
):
    """
    Start a pipeline run for a GitHub repository.
    Returns immediately with a run_id — poll /status/{run_id} for progress.
    """
    run_id = str(uuid4())
    # Map the wizard's cloud_provider string ("aws" / "azure" / "gcp") onto
    # the CloudProvider enum so the cloud_selector agent picks it up via
    # PipelineConfig.preferred_cloud.  Unknown values fall through to None,
    # which lets the selector apply its default.
    from backend.shared.schemas.pipeline_state import CloudProvider
    try:
        preferred_cloud = CloudProvider(request.cloud_provider.lower())
    except (ValueError, AttributeError):
        preferred_cloud = None
    config = PipelineConfig(
        custom_policies=request.custom_policies,
        require_architecture_approval=request.require_architecture_approval,
        require_extraction_approval=request.require_extraction_approval,
        preferred_cloud=preferred_cloud,
    )

    _runs[run_id] = {
        "status": "pending",
        "stage": "queued",
        "repo_url": request.repo_url,
        "architecture": None,
        "security_summary": None,
        "error": None,
    }

    # Persist the run immediately so the dashboard can show it (with all the
    # info it needs) even before the background task makes progress.
    create_pipeline_run(
        run_id=run_id,
        repo_url=request.repo_url,
        cloud_provider=request.cloud_provider,
        user_id=request.user_id or "api_user",
        org_id=request.org_id,
    )

    background_tasks.add_task(
        run_pipeline, run_id, request.repo_url, config,
        request.org_id or "", request.user_id or "api_user",
    )

    return PipelineRunResponse(
        run_id=run_id,
        status="pending",
        message=f"Pipeline started. Poll /api/v1/pipeline/status/{run_id}",
    )


async def _rehydrate_run(run_id: str) -> dict | None:
    """Rebuild an in-memory `_runs` entry for a run that isn't in the store —
    e.g. one created in a PREVIOUS server session (the `_runs` dict is
    in-process and lost on restart, but the DB row + checkpoint persist).

    Pulls the lifecycle fields from the DB and, when the checkpoint is still
    available (Postgres checkpointer, or same process), recovers the rich
    payloads and the live gate the run is paused at. Returns the entry (also
    stored in `_runs`) or None when the run isn't persisted at all.
    """
    from backend.api.db.session import SessionLocal
    from backend.api.db.models import PipelineRun

    db = SessionLocal()
    try:
        row = db.get(PipelineRun, run_id)
    finally:
        db.close()
    if row is None:
        return None

    entry: dict = {
        "status": row.status,
        "stage": row.stage,
        "repo_url": row.repo_url,
        "error": row.error,
        "architecture": None,
        "security_summary": None,
        "artifact_count": row.artifact_count or 0,
        "artifacts_blob_prefix": row.artifacts_blob_prefix,
        # Terminal runs are "done" (not resumable, but not stuck). Non-terminal
        # runs are only resumable if a live checkpoint gate is found below.
        "resumable": False,
    }

    # Best-effort: recover the detailed payloads + current pause from the
    # checkpoint. With the in-memory checkpointer this is a no-op after a
    # restart (the checkpoint is gone too) — the DB-only view above still
    # avoids a 404.
    try:
        from backend.orchestrator.pipeline.graph import (
            build_pipeline, get_checkpointer, pipeline_config,
        )
        cp    = await get_checkpointer()
        graph = build_pipeline(cp)
        snap  = await graph.aget_state(pipeline_config(run_id))
        vals  = snap.values or {}
        nxt   = set(snap.next or ())

        def _v(k):
            return vals.get(k) if isinstance(vals, dict) else getattr(vals, k, None)

        def _dump(obj):
            try:
                return obj.model_dump(mode="json") if hasattr(obj, "model_dump") else obj
            except Exception:
                return None

        ar = _v("architecture_report")
        if ar is not None:
            entry["architecture_report"] = _dump(ar)
        ssr = _v("source_security_report")
        if ssr is not None:
            entry["source_audit_report"] = _audit_to_dict(ssr)
        adr = _v("audit_report")
        if adr is not None:
            entry["iac_audit_report"] = _audit_to_dict(adr)
        pa = _v("proposed_architecture")
        if pa is not None:
            entry["proposed_architecture"] = _dump(pa)
        ice = _v("iac_cost_estimate")
        if ice is not None:
            entry["iac_cost_estimate"] = _dump(ice)
        fr = _v("finops_reports")
        if fr:
            entry["finops_reports"] = fr

        # The DB status can be stale (it was 'running' when the process died);
        # the checkpoint's `next` is authoritative about which gate it's at.
        gate_status = {
            "security_approval":     "awaiting_security_approval",
            "extraction_approval":   "awaiting_extraction_approval",
            "architecture_approval": "awaiting_architecture_approval",
            "human_approval":        "awaiting_approval",
        }
        for node, st in gate_status.items():
            if node in nxt:
                entry["status"] = st
                entry["resumable"] = True   # live checkpoint at a gate → can continue
                break
    except Exception as exc:
        logger.info("[pipeline] run %s — checkpoint rehydrate failed (%s); DB-only view",
                    run_id, exc)

    _runs[run_id] = entry
    return entry


@router.get("/status/{run_id}", response_model=RunStatusResponse)
async def get_run_status(run_id: str):
    """Get the current status and results of a pipeline run.

    Falls back to the DB + checkpoint for runs not in the in-memory store
    (e.g. after a server restart), so opening a persisted run never 404s.
    """
    run = _runs.get(run_id) or await _rehydrate_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return RunStatusResponse(
        run_id=run_id,
        repo_url=run.get("repo_url"),
        status=run["status"],
        stage=run["stage"],
        architecture=run.get("architecture"),
        architecture_report=run.get("architecture_report"),
        security_summary=run.get("security_summary"),
        source_audit_report=run.get("source_audit_report"),
        iac_audit_report=run.get("iac_audit_report"),
        proposed_architecture=run.get("proposed_architecture"),
        iac_cost_estimate=run.get("iac_cost_estimate"),
        finops_reports=run.get("finops_reports"),
        resumable=run.get("resumable", True),
        artifact_count=run.get("artifact_count", 0),
        artifacts_blob_prefix=run.get("artifacts_blob_prefix"),
        error=run.get("error"),
    )


# ── Persisted run history (dashboard) ─────────────────────────────────────────


class PipelineRunSummary(BaseModel):
    """One persisted run as the dashboard consumes it."""
    run_id: str
    repo_url: str
    repository_name: str
    status: str
    stage: str
    progress: int
    cloud_provider: str
    org_id: str | None = None
    user_id: str
    cost_estimate: float | None = None
    error: str | None = None
    artifacts_blob_prefix: str | None = None
    artifact_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None

    @classmethod
    def from_row(cls, row: PipelineRun) -> "PipelineRunSummary":
        return cls(
            run_id=row.id,
            repo_url=row.repo_url,
            repository_name=row.repository_name,
            status=row.status,
            stage=row.stage,
            progress=row.progress or 0,
            cloud_provider=row.cloud_provider,
            org_id=row.org_id,
            user_id=row.user_id,
            cost_estimate=row.cost_estimate,
            error=row.error,
            artifacts_blob_prefix=row.artifacts_blob_prefix,
            artifact_count=row.artifact_count or 0,
            created_at=row.created_at.isoformat() if row.created_at else None,
            updated_at=row.updated_at.isoformat() if row.updated_at else None,
            completed_at=row.completed_at.isoformat() if row.completed_at else None,
        )


class PipelineRunListResponse(BaseModel):
    total: int
    runs: list[PipelineRunSummary]


@router.get("/runs", response_model=PipelineRunListResponse)
async def list_runs(
    org_id: str | None = Query(None),
    user_id: str | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """List persisted pipeline runs for the dashboard, newest first."""
    query = db.query(PipelineRun)
    if org_id:
        query = query.filter(PipelineRun.org_id == org_id)
    if user_id:
        query = query.filter(PipelineRun.user_id == user_id)
    if status:
        query = query.filter(PipelineRun.status == status)
    rows = query.order_by(PipelineRun.created_at.desc()).limit(limit).all()
    return PipelineRunListResponse(
        total=len(rows),
        runs=[PipelineRunSummary.from_row(r) for r in rows],
    )


@router.get("/runs/{run_id}", response_model=PipelineRunSummary)
async def get_run(run_id: str, db: Session = Depends(get_db)):
    """Fetch a single persisted run."""
    row = db.get(PipelineRun, run_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return PipelineRunSummary.from_row(row)


@router.get("/artifacts/{run_id}")
async def get_run_artifacts(run_id: str):
    """Return a run's generated artifacts from blob storage as
    {filename: content}. Works for OLD runs whose local workspace is gone
    (e.g. a run that can't be resumed) — that's what `/terraform/{run_id}`
    can't do (it reads the workspace). Empty when nothing was persisted."""
    from backend.api.services.azure_blob_service import blob_service
    files = blob_service.download_run_artifacts(run_id)
    return {"run_id": run_id, "files": files, "count": len(files)}


@router.get("/terraform/{run_id}")
async def get_terraform(run_id: str):
    """
    Return the generated Terraform project for a completed run.
    Reads the multi-file project directly from the workspace.
    """
    from backend.shared.workspace import get_workspace

    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    workspace = get_workspace(run_id)
    # The IaC generator writes a real Terraform project: versions.tf,
    # provider.tf, variables.tf, main.tf, terraform.tfvars.example.
    # We serve them as soon as they exist on disk — i.e. the moment
    # iac_generator finishes — rather than waiting for the run to reach the
    # approval gate, so the wizard isn't stuck on "Generating Terraform"
    # through the (often slow) iac_security_scan / finops stages.
    files: dict[str, str] = {}
    for path in sorted(workspace.glob("*.tf")):
        files[path.name] = path.read_text(encoding="utf-8")
    for path in sorted(workspace.glob("*.tfvars.example")):
        files[path.name] = path.read_text(encoding="utf-8")

    if not files:
        # Distinguish "not generated yet" (still early in the pipeline) from
        # "generated but missing" so the client can keep polling sensibly.
        status = _runs[run_id]["status"]
        if status in ("completed", "blocked", "awaiting_approval"):
            raise HTTPException(status_code=404, detail="Terraform files not found")
        raise HTTPException(
            status_code=409,
            detail=f"Terraform not generated yet — status: {status}",
        )

    return {
        "run_id": run_id,
        "files": files,
        # Back-compat: `terraform` = the full project, every .tf concatenated.
        "terraform": "\n\n".join(
            content for name, content in sorted(files.items())
            if name.endswith(".tf")
        ),
    }


@router.get("/iac-artifacts/{run_id}")
async def get_iac_artifacts(run_id: str):
    """Return the run's generated container/orchestration artifacts —
    Dockerfiles, Kubernetes manifests, and Helm chart files — grouped by kind.

    Prefers the live in-memory capture (works even without blob storage). For
    older runs no longer in memory, falls back to the blob artifact store,
    regrouping its flat `dockerfiles/<svc>/Dockerfile`, `k8s/<f>`, `helm/<f>`
    paths back into the grouped shape the wizard expects.
    """
    run = _runs.get(run_id) or await _rehydrate_run(run_id)
    artifacts = (run or {}).get("iac_artifacts") if run else None
    if artifacts and any(artifacts.get(k) for k in
                         ("dockerfiles", "k8s_manifests", "helm_chart")):
        return {"run_id": run_id, **artifacts}

    # Fallback: regroup the flat blob artifact map.
    from backend.api.services.azure_blob_service import blob_service
    flat = blob_service.download_run_artifacts(run_id)
    dockerfiles: dict[str, str] = {}
    k8s_manifests: dict[str, str] = {}
    helm_chart: dict[str, str] = {}
    for path, content in (flat or {}).items():
        norm = path.replace("\\", "/")
        if norm.startswith("dockerfiles/"):
            # dockerfiles/<svc>/Dockerfile → key on <svc>
            parts = norm.split("/")
            svc = parts[1] if len(parts) >= 3 else (parts[-1] or "service")
            dockerfiles[svc] = content
        elif norm == "Dockerfile":
            dockerfiles["app"] = content
        elif norm.startswith("k8s/"):
            k8s_manifests[norm[len("k8s/"):]] = content
        elif norm.startswith("helm/"):
            helm_chart[norm[len("helm/"):]] = content
    return {
        "run_id": run_id,
        "dockerfiles": dockerfiles,
        "k8s_manifests": k8s_manifests,
        "helm_chart": helm_chart,
    }


def _apply_report_edits(report, edits: "ReportEdits") -> dict[str, int]:
    """Apply operator edits to the architecture report IN PLACE.

    Only provided (non-None) fields are touched — deterministic values
    are otherwise preserved.  Returns a small dict of counts for logging.
    Defensive throughout: a bad value for one field never aborts the
    rest (the operator can still approve a mostly-valid report).
    """
    counts = {"services": 0, "env": 0, "external": 0, "scaling": 0,
              "ingress": 0, "workloads": 0, "db_modes": 0}
    if report is None or edits is None:
        return counts

    # ── Per-service edits (match by name) ────────────────────────────
    if edits.services:
        by_name = {s.name: s for s in (report.services or [])}
        for se in edits.services:
            svc = by_name.get(se.name)
            if svc is None:
                continue
            touched = False
            if se.exposed_ports is not None:
                svc.exposed_ports = [int(p) for p in se.exposed_ports if int(p) > 0]
                touched = True
            if se.start_command is not None:
                svc.start_command = se.start_command
                touched = True
            if se.build_command is not None:
                svc.build_command = se.build_command
                touched = True
            if se.kind is not None:
                try:
                    svc.kind = ServiceKind(se.kind)
                    touched = True
                except ValueError:
                    logger.warning("[pipeline] ignoring invalid ServiceKind %r "
                                   "for service %s", se.kind, se.name)
            if touched:
                counts["services"] += 1

    # ── Env-var classification (secret / config split) ───────────────
    if edits.secret_env_vars is not None or edits.config_env_vars is not None:
        new_secret = list(edits.secret_env_vars) if edits.secret_env_vars is not None \
            else list(report.secret_env_vars or [])
        new_config = list(edits.config_env_vars) if edits.config_env_vars is not None \
            else list(report.config_env_vars or [])
        report.secret_env_vars = sorted(set(new_secret))
        report.config_env_vars = sorted(set(new_config))
        # Drop now-classified vars from the ambiguous review bucket.
        _classified = set(report.secret_env_vars) | set(report.config_env_vars)
        report.review_env_vars = [
            v for v in (report.review_env_vars or []) if v not in _classified
        ]
        counts["env"] = len(_classified)

    # ── External services (full replacement) ─────────────────────────
    if edits.external_services is not None:
        rebuilt: list[ExternalService] = []
        for es in edits.external_services:
            try:
                svc_type = ExternalServiceType(es.type)
            except ValueError:
                svc_type = ExternalServiceType.EXTERNAL_API
            rebuilt.append(ExternalService(
                type=svc_type,
                name=es.name,
                subtype=(es.subtype or "").lower(),
                source="operator-edited",
            ))
        report.external_services = rebuilt
        counts["external"] = len(rebuilt)

    # ── Ingress route security (TLS / auth toggles) ──────────────────
    if edits.ingress_routes:
        routes = report.ingress_routes or []
        # Index by (path, service_name); fall back to path-only match.
        by_key = {(r.path, r.service_name): r for r in routes}
        by_path: dict[str, list] = {}
        for r in routes:
            by_path.setdefault(r.path, []).append(r)
        for ie in edits.ingress_routes:
            route = by_key.get((ie.path, ie.service_name))
            if route is None:
                candidates = by_path.get(ie.path, [])
                route = candidates[0] if len(candidates) == 1 else None
            if route is None:
                continue
            touched = False
            if ie.tls_enabled is not None:
                route.tls_enabled = bool(ie.tls_enabled)
                touched = True
            if ie.auth_required is not None:
                route.auth_required = bool(ie.auth_required)
                touched = True
            if touched:
                counts["ingress"] += 1

    # ── Workload profiles (per-service sizing) ───────────────────────
    if edits.workload_profiles:
        by_svc = {p.service_name: p
                  for p in (report.services_workload_profiles or [])}
        for we in edits.workload_profiles:
            prof = by_svc.get(we.service_name)
            if prof is None:
                continue
            touched = False
            if we.recommended_replicas is not None:
                prof.recommended_replicas = max(0, int(we.recommended_replicas))
                touched = True
            if we.recommended_cpu is not None:
                prof.recommended_cpu = we.recommended_cpu
                touched = True
            if we.recommended_memory is not None:
                prof.recommended_memory = we.recommended_memory
                touched = True
            if touched:
                counts["workloads"] += 1

    # ── Managed-vs-external data service modes ───────────────────────
    if edits.data_service_modes is not None:
        cleaned = {
            str(k): ("external" if str(v).lower() == "external" else "managed")
            for k, v in edits.data_service_modes.items()
        }
        report.data_service_modes = cleaned
        counts["db_modes"] = len(cleaned)

    # ── Report-level scaling knobs ───────────────────────────────────
    for fld in ("min_cpu", "min_memory", "min_replicas", "enable_hpa",
                "hpa_min_replicas", "hpa_max_replicas",
                "hpa_target_cpu_percent", "hpa_target_memory_percent"):
        val = getattr(edits, fld, None)
        if val is not None:
            setattr(report, fld, val)
            counts["scaling"] += 1

    return counts


@router.post("/security-approval/{run_id}")
async def approve_or_reject_security(
    run_id: str,
    request: ApprovalRequest,
    background_tasks: BackgroundTasks,
):
    """Decide a run paused at the SECURITY-review gate (source-security
    compliance FAILED — unfixable HIGH/CRITICAL findings).

    `approved=True`  → override: accept the risk and resume into the pipeline.
    `approved=False` → block: follow the recommendation and terminate the run.
    """
    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    run = _runs[run_id]
    if run["status"] != "awaiting_security_approval":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot decide security gate for run with status "
                f"'{run['status']}'. Run must be in 'awaiting_security_approval'."
            ),
        )

    run["security_decision_comment"]   = request.comment
    run["security_decision_timestamp"] = (
        __import__("datetime").datetime.utcnow().isoformat()
    )

    # Both decisions resume the SAME graph from the security gate; the
    # `security_override` flag routes it to either the extraction gate
    # (override) or set_blocked → END (block). Resuming the block path (rather
    # than short-circuiting) means the run flows through set_blocked and ends
    # with a proper terminal 'blocked' status + stage, not a half-finished
    # 'failed' at cleanup_sandbox.
    from backend.orchestrator.pipeline.graph import (
        build_pipeline, get_checkpointer, pipeline_config,
    )
    cp    = await get_checkpointer()
    graph = build_pipeline(cp)
    cfg   = pipeline_config(run_id)

    if not request.approved:
        # Block — seed the reason (so set_blocked doesn't clobber the comment),
        # leave security_override False, and resume into set_blocked → END.
        reason = (
            "Blocked by critical security findings (user followed the "
            "recommendation)." + _comment_suffix(request.comment)
        )
        await graph.aupdate_state(cfg, {"security_override": False, "error": reason})
        run["status"] = "resuming"
        update_pipeline_run(run_id, status="resuming")
        logger.info("[pipeline] run %s — security gate BLOCKED by user, resuming to set_blocked", run_id)
        background_tasks.add_task(resume_pipeline, run_id, False)
        return {
            "run_id": run_id,
            "status": "blocked",
            "message": "Run blocked by security policy.",
        }

    # Override — accept the risk; resume into the extraction gate (continue).
    await graph.aupdate_state(cfg, {"security_override": True})
    run["status"] = "resuming"
    update_pipeline_run(run_id, status="resuming")
    logger.info("[pipeline] run %s — security gate OVERRIDDEN by user, resuming", run_id)
    background_tasks.add_task(resume_pipeline, run_id, False)
    return {
        "run_id": run_id,
        "status": "approved",
        "message": "Security findings acknowledged. Resuming the pipeline.",
    }


@router.post("/extraction-approval/{run_id}")
async def approve_or_reject_extraction(
    run_id: str,
    request: ApprovalRequest,
    background_tasks: BackgroundTasks,
):
    """Approve or reject a pipeline paused at the EXTRACTION-review gate.

    This is the verify-the-extracted-facts step that runs BEFORE cloud
    selection + architecture proposal. On approval we apply the operator's
    edits + confirmed-SaaS to the checkpointed `architecture_report`, set
    `extraction_approved=True`, and resume — so cloud_selector and
    architecture_proposer build on the user-validated facts. Rejection
    terminates the run.
    """
    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    run = _runs[run_id]
    if run["status"] != "awaiting_extraction_approval":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot approve/reject extraction for run with status "
                f"'{run['status']}'. Run must be in "
                "'awaiting_extraction_approval' status."
            ),
        )

    run["extraction_decision_comment"]   = request.comment
    run["extraction_decision_timestamp"] = (
        __import__("datetime").datetime.utcnow().isoformat()
    )

    from backend.orchestrator.pipeline.graph import (
        build_pipeline, get_checkpointer, pipeline_config,
    )
    cp    = await get_checkpointer()
    graph = build_pipeline(cp)
    cfg   = pipeline_config(run_id)
    snap  = await graph.aget_state(cfg)
    vals  = snap.values or {}
    report = vals.get("architecture_report") if isinstance(vals, dict) \
        else getattr(vals, "architecture_report", None)

    if not request.approved:
        run["status"] = "failed"
        run["error"]  = "Extracted analysis rejected by user." + _comment_suffix(request.comment)
        update_pipeline_run(run_id, status="failed", error=run["error"])
        cleanup_workspace(run_id)
        logger.info("[pipeline] run %s — extraction rejected. Comment: %s",
                    run_id, request.comment or "(none)")
        return {
            "run_id": run_id,
            "status": "rejected",
            "message": "Extracted analysis rejected. Pipeline cancelled.",
        }

    # ── Approved — apply edits + confirmed SaaS to the extracted report ────
    if report is not None and request.report_edits is not None:
        try:
            _ec = _apply_report_edits(report, request.report_edits)
            logger.info("[pipeline] run %s — applied report edits at extraction: %s",
                        run_id, _ec)
        except Exception as _exc:
            logger.warning("[pipeline] run %s — report-edit apply failed "
                           "(proceeding with unedited report): %r", run_id, _exc)

    if report is not None and request.confirmed_saas:
        _confirm = {str(rv).strip() for rv in request.confirmed_saas if str(rv).strip()}
        _existing_keys = {
            (e.type.value, (e.subtype or e.name or "").lower())
            for e in (report.external_services or [])
        }
        _promoted = 0
        for _saas in (report.inferred_saas or []):
            if _saas.raw_value not in _confirm:
                continue
            _es = _saas.to_external_service()
            _key = (_es.type.value, (_es.subtype or _es.name or "").lower())
            if _key in _existing_keys:
                continue
            _existing_keys.add(_key)
            report.external_services.append(_es)
            _promoted += 1
        if _promoted:
            logger.info("[pipeline] run %s — promoted %d confirmed SaaS into "
                        "external_services", run_id, _promoted)

    update_values: dict = {"extraction_approved": True}
    if report is not None:
        update_values["architecture_report"] = report
    await graph.aupdate_state(cfg, update_values)

    # Refresh the surfaced report so the frontend reflects the user's edits.
    if report is not None:
        try:
            _runs[run_id]["architecture_report"] = report.model_dump(mode="json")
        except Exception:
            pass

    run["status"] = "resuming"
    update_pipeline_run(run_id, status="resuming")
    logger.info("[pipeline] run %s — extraction approved, resuming pipeline", run_id)
    background_tasks.add_task(resume_pipeline, run_id, False)
    return {
        "run_id": run_id,
        "status": "approved",
        "message": "Extracted analysis approved. Resuming with cloud selection + architecture proposal.",
    }


@router.post("/architecture-approval/{run_id}")
async def approve_or_reject_architecture(
    run_id: str,
    request: ApprovalRequest,
    background_tasks: BackgroundTasks,
):
    """Approve or reject a pipeline paused at the architecture gate.

    On approval we apply operator edits + confirmed-SaaS to the checkpointed
    `architecture_report`, set `architecture_approved=True` via
    `aupdate_state`, and resume the SAME graph (which continues into artifact
    + IaC generation).  Rejection terminates the run.
    """
    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    run = _runs[run_id]

    if run["status"] != "awaiting_architecture_approval":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot approve/reject architecture for run with status "
                f"'{run['status']}'. Run must be in "
                "'awaiting_architecture_approval' status."
            ),
        )

    run["architecture_decision_comment"]   = request.comment
    run["architecture_decision_timestamp"] = (
        __import__("datetime").datetime.utcnow().isoformat()
    )

    # Load the checkpointed state for this run from the (single) graph.
    from backend.orchestrator.pipeline.graph import (
        build_pipeline, get_checkpointer, pipeline_config,
    )
    cp    = await get_checkpointer()
    graph = build_pipeline(cp)
    cfg   = pipeline_config(run_id)
    snap  = await graph.aget_state(cfg)
    vals  = snap.values or {}
    report = vals.get("architecture_report") if isinstance(vals, dict) \
        else getattr(vals, "architecture_report", None)

    if not request.approved:
        run["status"] = "failed"
        run["error"]  = "Architecture rejected by user." + _comment_suffix(request.comment)
        update_pipeline_run(run_id, status="failed", error=run["error"])
        cleanup_workspace(run_id)
        logger.info("[pipeline] run %s — architecture rejected. Comment: %s",
                    run_id, request.comment or "(none)")
        return {
            "run_id": run_id,
            "status": "rejected",
            "message": "Architecture rejected. Pipeline cancelled.",
        }

    # ── Approved ──────────────────────────────────────────────────────────
    # Apply operator edits to the report's key generation fields FIRST
    # (save-on-approve), so the SaaS promotion and the resumed run see them.
    if report is not None and request.report_edits is not None:
        try:
            _ec = _apply_report_edits(report, request.report_edits)
            logger.info("[pipeline] run %s — applied report edits: %s", run_id, _ec)
        except Exception as _exc:
            logger.warning(
                "[pipeline] run %s — report-edit apply failed (proceeding "
                "with unedited report): %r", run_id, _exc,
            )

    # Promote operator-CONFIRMED inferred-SaaS into external_services so the
    # resumed run wires their secrets/IAM.  Deduped so re-approval can't
    # double-add.
    if report is not None and request.confirmed_saas:
        _confirm = {str(rv).strip() for rv in request.confirmed_saas if str(rv).strip()}
        _existing_keys = {
            (e.type.value, (e.subtype or e.name or "").lower())
            for e in (report.external_services or [])
        }
        _promoted = 0
        for _saas in (report.inferred_saas or []):
            if _saas.raw_value not in _confirm:
                continue
            _es = _saas.to_external_service()
            _key = (_es.type.value, (_es.subtype or _es.name or "").lower())
            if _key in _existing_keys:
                continue
            _existing_keys.add(_key)
            report.external_services.append(_es)
            _promoted += 1
        if _promoted:
            logger.info("[pipeline] run %s — promoted %d confirmed SaaS into "
                        "external_services", run_id, _promoted)

    # Write the decision (+ edited report) into the checkpoint, then resume.
    update_values: dict = {
        "architecture_approved": True,
        "sandbox_created":       False,
    }
    if report is not None:
        update_values["architecture_report"] = report
    await graph.aupdate_state(cfg, update_values)

    run["status"] = "resuming"
    update_pipeline_run(run_id, status="resuming")
    logger.info("[pipeline] run %s — architecture approved, resuming pipeline", run_id)
    background_tasks.add_task(resume_pipeline, run_id, False)
    return {
        "run_id": run_id,
        "status": "approved",
        "message": "Architecture approved. Resuming with artifact + IaC generation.",
    }


@router.post("/approval/{run_id}")
async def approve_or_reject(
    run_id: str,
    request: ApprovalRequest,
    background_tasks: BackgroundTasks,
):
    """
    Approve or reject a pipeline that is awaiting human approval.

    The developer reaches this gate AFTER the FinOps cost report is available
    on /status/{run_id}, so the decision is cost-informed.  On approval we
    resume the post-approval pipeline (the observability deploy/observe stage)
    from the state we paused on; on rejection the run terminates.
    """
    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    run = _runs[run_id]

    if run["status"] != "awaiting_approval":
        raise HTTPException(
            status_code=409,
            detail=f"Cannot approve/reject run with status '{run['status']}'. "
            "Run must be in 'awaiting_approval' status.",
        )

    # Store the approval decision
    run["pr_approved"] = request.approved
    run["approval_comment"] = request.comment
    run["approval_timestamp"] = __import__("datetime").datetime.utcnow().isoformat()

    if not request.approved:
        # Mark as rejected — terminate pipeline
        run["status"] = "failed"
        run["error"] = "Pipeline rejected by user." + _comment_suffix(request.comment)
        update_pipeline_run(run_id, status="failed", error=run["error"])
        cleanup_workspace(run_id)
        logger.info(
            f"[pipeline] run {run_id} rejected. "
            f"Comment: {request.comment or '(none)'}"
        )
        return {
            "run_id": run_id,
            "status": "rejected",
            "message": "Pipeline rejected. Deployment cancelled.",
        }

    # Approved — set pr_approved on the checkpointed state and resume the SAME
    # graph; it continues from the human_approval interrupt into observability
    # (the deploy/observe stage).
    from backend.orchestrator.pipeline.graph import (
        build_pipeline, get_checkpointer, pipeline_config,
    )
    cp    = await get_checkpointer()
    graph = build_pipeline(cp)
    cfg   = pipeline_config(run_id)
    await graph.aupdate_state(cfg, {
        "pr_approved":     True,
        "sandbox_created": False,
    })

    run["status"] = "resuming"
    update_pipeline_run(run_id, status="resuming")
    logger.info(
        "[pipeline] run %s approved — resuming deployment. Comment: %s",
        run_id, request.comment or "(none)",
    )
    background_tasks.add_task(resume_pipeline, run_id, True)
    return {
        "run_id": run_id,
        "status": "approved",
        "message": "Pipeline approved. Resuming deployment (observability stage).",
    }
