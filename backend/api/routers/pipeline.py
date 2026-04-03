"""Pipeline orchestration endpoints."""

import asyncio
import logging
from uuid import uuid4

from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel

from backend.shared.schemas.pipeline_state import PipelineState, PipelineConfig
from backend.shared.workspace import cleanup_workspace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/pipeline", tags=["pipeline"])

# In-memory run store — replace with Redis/PostgreSQL later
_runs: dict[str, dict] = {}


# ── Request / Response models ─────────────────────────────────────────────────

class PipelineRequest(BaseModel):
    repo_url: str
    cloud_provider: str = "aws"
    policy_profile: str = "standard"


class PipelineRunResponse(BaseModel):
    run_id: str
    status: str
    message: str


class RunStatusResponse(BaseModel):
    run_id: str
    status: str  # pending | running | completed | failed | blocked
    stage: str  # which agent is currently running
    architecture: dict | None
    security_summary: dict | None
    error: str | None


# ── Background pipeline runner ────────────────────────────────────────────────

async def run_pipeline(run_id: str, repo_url: str, config: PipelineConfig):
    """Runs the full agent pipeline via LangGraph in the background."""
    _runs[run_id]["status"] = "running"

    try:
        from backend.orchestrator.pipeline.graph import build_pipeline

        state = PipelineState(
            run_id=run_id,
            user_id="api_user",
            repo_url=repo_url,
            config=config,
        )

        # Build and invoke the compiled pipeline graph
        graph = build_pipeline()

        # Invoke the graph and track progress
        def invoke_graph():
            for event in graph.stream(state):
                # event is typically {node_name: {state_updates}}
                for node, node_output in event.items():
                    _runs[run_id]["stage"] = node
                    logger.info(f"[pipeline] run {run_id} — completed node: {node}")
            return state

        # Run in thread pool since graph.stream is sync
        final_state = await asyncio.to_thread(invoke_graph)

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

    except Exception as e:
        logger.error(f"[pipeline] run {run_id} failed: {e}", exc_info=True)
        _runs[run_id]["status"] = "failed"
        _runs[run_id]["error"] = str(e)

    finally:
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
    config = PipelineConfig(
        policy_profile=request.policy_profile,
    )

    _runs[run_id] = {
        "status": "pending",
        "stage": "queued",
        "repo_url": request.repo_url,
        "architecture": None,
        "security_summary": None,
        "error": None,
    }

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
        status=run["status"],
        stage=run["stage"],
        architecture=run.get("architecture"),
        security_summary=run.get("security_summary"),
        error=run.get("error"),
    )


@router.get("/terraform/{run_id}")
async def get_terraform(run_id: str):
    """
    Return the generated Terraform for a completed run.
    Reads directly from the workspace.
    """
    from backend.shared.workspace import get_workspace

    if run_id not in _runs:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    if _runs[run_id]["status"] not in ("completed", "blocked"):
        raise HTTPException(
            status_code=409,
            detail=f"Run not finished yet — status: {_runs[run_id]['status']}",
        )

    workspace = get_workspace(run_id)
    tf_file = workspace / "main.tf"

    if not tf_file.exists():
        raise HTTPException(status_code=404, detail="Terraform file not found")

    return {
        "run_id": run_id,
        "terraform": tf_file.read_text(encoding="utf-8"),
    }
