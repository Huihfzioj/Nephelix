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


# ── Request / Response models ─────────────────────────────────────────────────

class PipelineRequest(BaseModel):
    repo_url: str
    cloud_provider: str = "aws"
    policy_profile: str = "standard"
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

async def run_pipeline(run_id: str, repo_url: str, config: PipelineConfig):
    """Runs the full agent pipeline via LangGraph in the background."""
    _runs[run_id]["status"] = "running"
    update_pipeline_run(run_id, status="running")

    try:
        from backend.orchestrator.pipeline.graph import build_pipeline

        state = PipelineState(
            run_id=run_id,
            user_id="api_user",
            repo_url=repo_url,
            config=config,
        )

        # Build and invoke the compiled pipeline graph.  We use the ASYNC
        # iterator (`astream`) because every node in the graph is an
        # `async def` — `setup_sandbox` does `await vcs.sandbox(...).__aenter__()`,
        # the BaseAgent.run is async, every gate is async, etc.  Calling
        # `graph.stream(...)` (sync) on an async node raises:
        #   No synchronous function provided to "setup_sandbox".  Either
        #   initialize with a synchronous function or invoke via the async
        #   API (ainvoke, astream, etc.)
        # Switching to astream both fixes that and removes the
        # `asyncio.to_thread` wrapper — we're already inside an async
        # background task so the event loop drives the graph directly.
        graph_obj = build_pipeline()
        # The CompiledGraph (build_pipeline returns a StateGraph; some
        # langgraph versions require an explicit `.compile()` to expose
        # streaming).  We accept either.
        graph = graph_obj.compile() if hasattr(graph_obj, "compile") else graph_obj

        def _audit_to_dict(ar):
            if ar is None:
                return None
            return {
                "fixable_findings":   list(ar.fixable_findings),
                "unfixable_findings": list(ar.unfixable_findings),
                "critical_count":     ar.critical_count,
                "high_count":         ar.high_count,
                "compliance_passed":  ar.compliance_passed,
                # Soft scanner failures.  Step 2 of the wizard renders these
                # as a banner so a "0 findings" result with an underlying
                # scanner failure doesn't read as "clean repo."
                "scanner_warnings":   list(getattr(ar, "scanner_warnings", []) or []),
            }

        final_state = state
        # Accumulator — track the live PipelineState across all node events.
        # LangGraph's astream yields per-node DELTAS (dicts), NOT full
        # state snapshots, so we have to merge them ourselves.  Without
        # this, a pause at the architecture-approval gate would save
        # the ORIGINAL input state (with architecture_report=None,
        # proposed_architecture=None, …), and the resumed tail pipeline
        # would crash on `Agent artifact_generator requires
        # architecture_report in state but it is None`.
        accumulated_state = state
        # Fields that exist on PipelineState — used to filter out
        # incidental keys (e.g. langgraph's own bookkeeping) before we
        # merge a node's update into the accumulator.
        _state_fields = set(PipelineState.model_fields.keys())
        paused_at_gate = False

        async for event in graph.astream(state):
            # event is {node_name: state_updates}.  In some langgraph
            # versions there's also a `__end__` sentinel — skip it.
            for node, node_output in event.items():
                if node == "__end__":
                    continue

                _runs[run_id]["stage"] = node
                update_pipeline_run(run_id, stage=node)
                # Log enough info that "I don't see source_security_scan in
                # the logs" can be diagnosed at a glance: node name, the
                # type of node_output, and the top-level keys it carries.
                if isinstance(node_output, dict):
                    _keys = sorted(node_output.keys())
                    logger.info(
                        "[pipeline] run %s — node %s emitted dict with keys=%s",
                        run_id, node, _keys,
                    )
                else:
                    logger.info(
                        "[pipeline] run %s — node %s emitted %s",
                        run_id, node, type(node_output).__name__,
                    )

                def _get(key: str):
                    if isinstance(node_output, dict):
                        return node_output.get(key)
                    return getattr(node_output, key, None)

                # ── Merge this node's update into the accumulator so the
                # paused-state snapshot we save (and the post-loop
                # final_state) reflects ALL agent outputs up to this point.
                try:
                    if isinstance(node_output, dict):
                        _patch = {k: v for k, v in node_output.items() if k in _state_fields}
                        if _patch:
                            accumulated_state = accumulated_state.model_copy(update=_patch)
                    elif isinstance(node_output, PipelineState):
                        accumulated_state = node_output
                except Exception as _merge_exc:
                    logger.warning(
                        "[pipeline] run %s — could not merge state update from %s: %r",
                        run_id, node, _merge_exc,
                    )

                # Surface agent-side errors (BaseAgent.run returns
                # {"error": ..., "status": "failed"} when _execute raises).
                _err = _get("error")
                if _err:
                    logger.error(
                        "[pipeline] run %s — node %s reported error: %s",
                        run_id, node, _err,
                    )

                if node == "source_security_scan":
                    ar = _get("source_security_report")
                    if ar:
                        logger.info(
                            "[pipeline] run %s — source scan complete: "
                            "critical=%d high=%d fixable=%d unfixable=%d",
                            run_id,
                            ar.critical_count, ar.high_count,
                            len(ar.fixable_findings), len(ar.unfixable_findings),
                        )
                        _runs[run_id]["source_audit_report"] = _audit_to_dict(ar)
                        _runs[run_id]["security_summary"] = {
                            "compliance_passed": ar.compliance_passed,
                            "fixable":           len(ar.fixable_findings),
                            "unfixable":         len(ar.unfixable_findings),
                            "critical":          ar.critical_count,
                            "high":              ar.high_count,
                        }
                    else:
                        logger.warning(
                            "[pipeline] run %s — source_security_scan node ran "
                            "but emitted no source_security_report (node_output keys=%s)",
                            run_id,
                            sorted(node_output.keys()) if isinstance(node_output, dict)
                            else dir(node_output),
                        )
                elif node == "code_intelligence":
                    ar = _get("architecture_report")
                    if ar:
                        # Legacy summary for back-compat (older clients
                        # only consume this field).
                        _runs[run_id]["architecture"] = {
                            "primary_language":  ar.primary_language,
                            "frameworks":        ar.frameworks,
                            "architecture_type": ar.architecture_type.value
                                if hasattr(ar.architecture_type, "value")
                                else str(ar.architecture_type),
                            "exposed_ports":     list(ar.exposed_ports),
                            "has_dockerfile":    ar.has_dockerfile,
                        }
                        # Full serialised report — services, edges,
                        # dependencies, external services, the works.
                        # Step 3 of the wizard renders these instead of
                        # the placeholder topology.
                        try:
                            _runs[run_id]["architecture_report"] = (
                                ar.model_dump(mode="json")
                                if hasattr(ar, "model_dump")
                                else dict(ar)
                            )
                        except Exception as _exc:
                            logger.warning(
                                "[pipeline] could not serialize architecture_report: %r",
                                _exc,
                            )
                elif node == "architecture_proposer":
                    # Snapshot the proposer's frozen DeploymentArchitecture
                    # so Step 3 of the wizard can render it for user review.
                    pa = _get("proposed_architecture")
                    if pa:
                        try:
                            _runs[run_id]["proposed_architecture"] = (
                                pa.model_dump(mode="json")
                                if hasattr(pa, "model_dump")
                                else dict(pa)
                            )
                        except Exception as _exc:
                            logger.warning(
                                "[pipeline] could not serialize proposed_architecture: %r",
                                _exc,
                            )
                elif node in {"iac_security_scan", "security_compliance"}:
                    ar = _get("audit_report")
                    if ar:
                        _runs[run_id]["iac_audit_report"] = _audit_to_dict(ar)

                # Architecture-approval gate — pipeline pauses here after
                # architecture_proposer when `require_architecture_approval`
                # is True.  Step 3 of the wizard shows the proposed
                # architecture and lets the user accept / reject via POST
                # /pipeline/architecture-approval/{run_id}, which resumes
                # the "tail" pipeline (artifact_generator → iac_generator
                # → … → finops) from the saved state.
                if node == "architecture_approval":
                    _runs[run_id]["status"] = "awaiting_architecture_approval"
                    update_pipeline_run(
                        run_id, status="awaiting_architecture_approval",
                    )
                    # Save the FULL accumulated state — architecture_report
                    # from code_intelligence, proposed_architecture from
                    # architecture_proposer, source_security_report,
                    # cloud_selection, every prior agent's output.  The
                    # tail pipeline can't run without these.
                    _runs[run_id]["paused_state"] = accumulated_state
                    logger.info(
                        "[pipeline] run %s — PAUSED at architecture approval gate "
                        "(accumulated state has: architecture_report=%s, "
                        "proposed_architecture=%s, cloud_selection=%s)",
                        run_id,
                        bool(accumulated_state.architecture_report),
                        bool(accumulated_state.proposed_architecture),
                        bool(accumulated_state.cloud_selection),
                    )
                    paused_at_gate = True
                    break

                # Pause-at-gate signal.  The PipelineState mutator pattern
                # would let us merge state updates here but we don't need to
                # — the graph itself yields no more events after the gate,
                # the user resumes via POST /approval which (in a future
                # iteration) will re-enter the graph from this point.
                if node == "human_approval":
                    _runs[run_id]["status"] = "awaiting_approval"
                    update_pipeline_run(run_id, status="awaiting_approval")
                    # Artifacts (Dockerfiles, K8s, Terraform) are fully
                    # generated by the time we reach this gate — persist them
                    # now so they're available even while the run waits.
                    persist_run_artifacts(run_id, accumulated_state.iac_output)
                    logger.info(
                        "[pipeline] run %s — PAUSED at human approval gate", run_id,
                    )
                    paused_at_gate = True
                    break

                # Keep `final_state` pointing at the accumulator so the
                # post-loop "extract results" block sees the merged state
                # rather than the original input.
                final_state = accumulated_state

            if paused_at_gate:
                break

        # Check if we're at an approval gate (paused).  Both the architecture
        # gate (early — Step 3 of the wizard) and the final human approval
        # gate (Step 6 of the wizard) suspend here without falling through
        # to the post-pipeline "extract results" / cleanup blocks.
        if _runs[run_id]["status"] in (
            "awaiting_approval", "awaiting_architecture_approval",
        ):
            logger.info(
                "[pipeline] run %s — paused at %s, waiting for user decision",
                run_id, _runs[run_id]["status"],
            )
            return

        # Extract results from final state
        if final_state.architecture_report:
            _runs[run_id]["architecture"] = {
                "primary_language": final_state.architecture_report.primary_language,
                "frameworks": final_state.architecture_report.frameworks,
                "architecture_type": final_state.architecture_report.architecture_type.value,
                "exposed_ports": final_state.architecture_report.exposed_ports,
                "has_dockerfile": final_state.architecture_report.has_dockerfile,
            }

        if final_state.audit_report:
            _runs[run_id]["security_summary"] = {
                "compliance_passed": final_state.audit_report.compliance_passed,
                "fixable": len(final_state.audit_report.fixable_findings),
                "unfixable": len(final_state.audit_report.unfixable_findings),
                "critical": final_state.audit_report.critical_count,
                "high": final_state.audit_report.high_count,
            }

        # Determine final status from pipeline state
        final_status = final_state.status or "completed"
        if final_state.status == "failed" or final_state.error:
            final_status = "failed"
        elif final_state.status == "blocked":
            final_status = "blocked"
        else:
            final_status = "completed"

        _runs[run_id]["status"] = final_status
        _runs[run_id]["stage"] = "done"

        # Persist generated artifacts to blob storage and finalise the row.
        persist_run_artifacts(run_id, final_state.iac_output)
        update_pipeline_run(run_id, status=final_status, stage="done")

    except Exception as e:
        logger.error(f"[pipeline] run {run_id} failed: {e}", exc_info=True)
        _runs[run_id]["status"] = "failed"
        _runs[run_id]["error"] = str(e)
        update_pipeline_run(run_id, status="failed", error=str(e))

    finally:
        # Don't reap the workspace while the pipeline is paused at EITHER
        # of the two gates — the user is still actively reviewing.
        if _runs[run_id]["status"] not in (
            "awaiting_approval", "awaiting_architecture_approval",
        ):
            cleanup_workspace(run_id)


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
        policy_profile=request.policy_profile,
        require_architecture_approval=request.require_architecture_approval,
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
        policy_profile=request.policy_profile,
        user_id=request.user_id or "api_user",
        org_id=request.org_id,
    )

    background_tasks.add_task(run_pipeline, run_id, request.repo_url, config)

    return PipelineRunResponse(
        run_id=run_id,
        status="pending",
        message=f"Pipeline started. Poll /api/v1/pipeline/status/{run_id}",
    )


@router.get("/status/{run_id}", response_model=RunStatusResponse)
async def get_run_status(run_id: str):
    """Get the current status and results of a pipeline run."""
    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    run = _runs[run_id]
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
    policy_profile: str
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
            policy_profile=row.policy_profile,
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


@router.get("/terraform/{run_id}")
async def get_terraform(run_id: str):
    """
    Return the generated Terraform project for a completed run.
    Reads the multi-file project directly from the workspace.
    """
    from backend.shared.workspace import get_workspace

    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    if _runs[run_id]["status"] not in ("completed", "blocked", "awaiting_approval"):
        raise HTTPException(
            status_code=409,
            detail=f"Run not finished yet — status: {_runs[run_id]['status']}",
        )

    workspace = get_workspace(run_id)
    # The IaC generator writes a real Terraform project: versions.tf,
    # provider.tf, variables.tf, main.tf, terraform.tfvars.example.
    files: dict[str, str] = {}
    for path in sorted(workspace.glob("*.tf")):
        files[path.name] = path.read_text(encoding="utf-8")
    for path in sorted(workspace.glob("*.tfvars.example")):
        files[path.name] = path.read_text(encoding="utf-8")

    if not files:
        raise HTTPException(status_code=404, detail="Terraform files not found")

    return {
        "run_id": run_id,
        "files": files,
        # Back-compat: `terraform` = the full project, every .tf concatenated.
        "terraform": "\n\n".join(
            content for name, content in sorted(files.items())
            if name.endswith(".tf")
        ),
    }

# ── Architecture-approval gate (Step 3 of the wizard) ─────────────────────────


async def run_tail_pipeline(run_id: str, state: PipelineState):
    """Resume the pipeline from `artifact_generator` onwards.

    Driven by `build_tail_pipeline` which contains only the post-
    architecture-approval nodes.  We re-use the same astream loop logic
    as the main runner so per-node intermediate state (Terraform files,
    IaC audit findings, the human-approval pause) is captured the same way.
    """
    _runs[run_id]["status"] = "running"
    update_pipeline_run(run_id, status="running")
    # Track the live iac_output across node deltas so we can persist artifacts
    # at the human-approval gate / on completion (astream yields per-node
    # dicts, not full snapshots).
    accumulated_iac_output = state.iac_output
    try:
        from backend.orchestrator.pipeline.graph import build_tail_pipeline
        graph = build_tail_pipeline()

        def _audit_to_dict(ar):
            if ar is None:
                return None
            return {
                "fixable_findings":   list(ar.fixable_findings),
                "unfixable_findings": list(ar.unfixable_findings),
                "critical_count":     ar.critical_count,
                "high_count":         ar.high_count,
                "compliance_passed":  ar.compliance_passed,
                "scanner_warnings":   list(getattr(ar, "scanner_warnings", []) or []),
            }

        paused_at_gate = False
        final_state = state

        async for event in graph.astream(state):
            for node, node_output in event.items():
                if node == "__end__":
                    continue
                _runs[run_id]["stage"] = node
                update_pipeline_run(run_id, stage=node)
                logger.info(
                    "[pipeline] run %s (tail) — node %s emitted %s",
                    run_id, node, type(node_output).__name__,
                )

                def _get(key: str):
                    if isinstance(node_output, dict):
                        return node_output.get(key)
                    return getattr(node_output, key, None)

                _err = _get("error")
                if _err:
                    logger.error(
                        "[pipeline] run %s (tail) — node %s error: %s",
                        run_id, node, _err,
                    )

                # Capture artifacts as the artifact / iac nodes emit them.
                _io = _get("iac_output")
                if _io is not None:
                    accumulated_iac_output = _io

                if node in {"iac_security_scan", "security_compliance"}:
                    ar = _get("audit_report")
                    if ar:
                        _runs[run_id]["iac_audit_report"] = _audit_to_dict(ar)

                if node == "human_approval":
                    _runs[run_id]["status"] = "awaiting_approval"
                    update_pipeline_run(run_id, status="awaiting_approval")
                    persist_run_artifacts(run_id, accumulated_iac_output)
                    logger.info(
                        "[pipeline] run %s (tail) — PAUSED at human approval gate",
                        run_id,
                    )
                    paused_at_gate = True
                    break

                if isinstance(node_output, PipelineState):
                    final_state = node_output

            if paused_at_gate:
                break

        if _runs[run_id]["status"] == "awaiting_approval":
            return

        # Determine final status from pipeline state
        final_status = "completed"
        if final_state.status == "failed" or final_state.error:
            final_status = "failed"
        elif final_state.status == "blocked":
            final_status = "blocked"

        _runs[run_id]["status"] = final_status
        _runs[run_id]["stage"] = "done"

        persist_run_artifacts(run_id, accumulated_iac_output)
        update_pipeline_run(run_id, status=final_status, stage="done")

    except Exception as e:
        logger.error("[pipeline] run %s (tail) failed: %s", run_id, e, exc_info=True)
        _runs[run_id]["status"] = "failed"
        _runs[run_id]["error"] = str(e)
        update_pipeline_run(run_id, status="failed", error=str(e))

    finally:
        if _runs[run_id]["status"] not in (
            "awaiting_approval", "awaiting_architecture_approval",
        ):
            cleanup_workspace(run_id)


def _apply_report_edits(report, edits: "ReportEdits") -> dict[str, int]:
    """Apply operator edits to the architecture report IN PLACE.

    Only provided (non-None) fields are touched — deterministic values
    are otherwise preserved.  Returns a small dict of counts for logging.
    Defensive throughout: a bad value for one field never aborts the
    rest (the operator can still approve a mostly-valid report).
    """
    counts = {"services": 0, "env": 0, "external": 0, "scaling": 0}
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

    # ── Report-level scaling knobs ───────────────────────────────────
    for fld in ("min_cpu", "min_memory", "min_replicas", "enable_hpa",
                "hpa_min_replicas", "hpa_max_replicas",
                "hpa_target_cpu_percent", "hpa_target_memory_percent"):
        val = getattr(edits, fld, None)
        if val is not None:
            setattr(report, fld, val)
            counts["scaling"] += 1

    return counts


@router.post("/architecture-approval/{run_id}")
async def approve_or_reject_architecture(
    run_id: str,
    request: ApprovalRequest,
    background_tasks: BackgroundTasks,
):
    """Approve or reject a pipeline that is paused at the architecture gate.

    On approval, flips `state.architecture_approved=True` and kicks off
    the tail pipeline (`artifact_generator → iac_generator → ... → finops`)
    on the saved `PipelineState`.  Rejection terminates the run.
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

    saved_state: PipelineState | None = run.get("paused_state")
    if saved_state is None:
        raise HTTPException(
            status_code=500,
            detail="Paused state missing for this run — cannot resume.",
        )

    run["architecture_decision_comment"]   = request.comment
    run["architecture_decision_timestamp"] = (
        __import__("datetime").datetime.utcnow().isoformat()
    )

    if request.approved:
        # Apply operator edits to the report's key generation fields FIRST
        # (save-on-approve), so the SaaS promotion below and the tail
        # pipeline both see the edited report.
        if request.report_edits is not None and saved_state.architecture_report is not None:
            try:
                _ec = _apply_report_edits(
                    saved_state.architecture_report, request.report_edits,
                )
                logger.info(
                    "[pipeline] run %s — applied report edits: %s", run_id, _ec,
                )
            except Exception as _exc:
                logger.warning(
                    "[pipeline] run %s — report-edit apply failed (proceeding "
                    "with unedited report): %r", run_id, _exc,
                )

        # Promote any operator-CONFIRMED inferred-SaaS into the
        # deterministic external_services list, so the tail pipeline wires
        # their secrets/IAM.  Anchored by raw_value; only entries the user
        # ticked in the wizard are promoted, deduped against existing
        # services (by subtype/name) so a re-approval can't double-add.
        if request.confirmed_saas and saved_state.architecture_report is not None:
            _report = saved_state.architecture_report
            _confirm = {str(rv).strip() for rv in request.confirmed_saas if str(rv).strip()}
            _existing_keys = {
                (e.type.value, (e.subtype or e.name or "").lower())
                for e in (_report.external_services or [])
            }
            _promoted = 0
            for _saas in (_report.inferred_saas or []):
                if _saas.raw_value not in _confirm:
                    continue
                _es = _saas.to_external_service()
                _key = (_es.type.value, (_es.subtype or _es.name or "").lower())
                if _key in _existing_keys:
                    continue
                _existing_keys.add(_key)
                _report.external_services.append(_es)
                _promoted += 1
            if _promoted:
                logger.info(
                    "[pipeline] run %s — promoted %d confirmed SaaS into "
                    "external_services", run_id, _promoted,
                )

        # Build the resumed state with the user's decision applied.
        # `vcs_adapter` is cleared because the sandbox was already destroyed
        # by `cleanup_sandbox` during the main run; carrying a stale handle
        # would make any tail-side validation that checks `vcs_adapter`
        # fall over.  The tail nodes (artifact_generator / iac_generator /
        # …) operate purely on `architecture_report` / `proposed_architecture`
        # so they don't need the sandbox.
        resumed_state = saved_state.model_copy(update={
            "architecture_approved": True,
            "vcs_adapter":           None,
            "sandbox_created":       False,
        })
        run["status"] = "resuming"
        run.pop("paused_state", None)
        update_pipeline_run(run_id, status="resuming")
        logger.info(
            "[pipeline] run %s — architecture approved, resuming tail pipeline",
            run_id,
        )
        background_tasks.add_task(run_tail_pipeline, run_id, resumed_state)
        return {
            "run_id": run_id,
            "status": "approved",
            "message": "Architecture approved. Resuming with artifact + IaC generation.",
        }

    run["status"] = "failed"
    run["error"] = (
        f"Architecture rejected by user. Comment: {request.comment}"
    )
    run.pop("paused_state", None)
    update_pipeline_run(run_id, status="failed", error=run["error"])
    logger.info(
        "[pipeline] run %s — architecture rejected. Comment: %s",
        run_id, request.comment or "(none)",
    )
    return {
        "run_id": run_id,
        "status": "rejected",
        "message": "Architecture rejected. Pipeline cancelled.",
    }


@router.post("/approval/{run_id}")
async def approve_or_reject(run_id: str, request: ApprovalRequest):
    """
    Approve or reject a pipeline that is awaiting human approval.
    
    This endpoint is called when the pipeline reaches the human approval gate.
    After calling this, the pipeline will resume and proceed to deployment (if approved)
    or terminate (if rejected).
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

    if request.approved:
        # Mark as approved — pipeline will resume from here
        # (In production, you'd trigger a continuation or webhook handler)
        run["status"] = "resuming"
        update_pipeline_run(run_id, status="resuming")
        logger.info(
            f"[pipeline] run {run_id} approved. "
            f"Comment: {request.comment or '(none)'}"
        )
        return {
            "run_id": run_id,
            "status": "approved",
            "message": "Pipeline approved and will resume deployment.",
        }
    else:
        # Mark as rejected — terminate pipeline
        run["status"] = "failed"
        run["error"] = f"Pipeline rejected by user. Comment: {request.comment}"
        update_pipeline_run(run_id, status="failed", error=run["error"])
        logger.info(
            f"[pipeline] run {run_id} rejected. "
            f"Comment: {request.comment or '(none)'}"
        )
        return {
            "run_id": run_id,
            "status": "rejected",
            "message": "Pipeline rejected. Deployment cancelled.",
        }
