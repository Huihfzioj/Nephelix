"""Source security-scan endpoints.

Standalone counterpart to the full pipeline: the frontend's security tab
posts a repository URL here, the platform spins up a sandbox, runs the
SourceSecurityScanAgent (Trivy + Semgrep, optional Joern), and exposes
the resulting vulnerability findings for display.

Unlike /api/v1/pipeline/run this does NOT run cloud selection, IaC
generation, etc. — it only clones the repo into a sandbox and scans it.
"""

import asyncio
import logging
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/security-scan", tags=["security-scan"])

# In-memory scan store — mirrors pipeline.py; replace with Redis/PostgreSQL later.
_scans: dict[str, dict] = {}


# ── Request / Response models ─────────────────────────────────────────────────

class ScanRequest(BaseModel):
    repo_url: str
    # "standard" → Trivy + Semgrep; "strict" → also Joern deep analysis.
    policy_profile: str = "standard"


class ScanRunResponse(BaseModel):
    scan_id: str
    status: str
    message: str


class ScanStatusResponse(BaseModel):
    scan_id: str
    status: str  # pending | running | completed | failed
    repo_url: str
    summary: dict | None
    findings: list[dict]
    error: str | None


class FixToCommit(BaseModel):
    """One approved LLM-proposed fix — the `before` snippet is replaced with
    `after` in `file`. These come from a finding's `proposed_fix`."""
    file: str
    before: str
    after: str


class CommitFixesRequest(BaseModel):
    repo_url: str
    fixes: list[FixToCommit]
    branch: str = "nephelix/security-fixes"
    open_pr: bool = True


class CommitFixesResponse(BaseModel):
    branch: str
    commit_sha: str | None
    commit_url: str | None
    pr_url: str | None
    applied: list[str]                  # files that were changed + committed
    skipped: list[dict]                 # [{file, reason}, ...]


# ── Background scan runner ────────────────────────────────────────────────────

async def _run_scan(scan_id: str, repo_url: str, policy_profile: str) -> None:
    """Clone `repo_url` into a sandbox, run the source security scan, and
    store the findings in `_scans[scan_id]`."""
    _scans[scan_id]["status"] = "running"

    # Imported lazily — pulls in the orchestrator only when a scan runs,
    # keeping API startup light (same pattern as routers/pipeline.py).
    from backend.vcs_adapter.github import GitHubAdapter
    from backend.shared.config import settings
    from backend.shared.schemas.pipeline_state import PipelineState, PipelineConfig
    from backend.orchestrator.agents.source_security_scan.agent import (
        SourceSecurityScanAgent,
    )

    try:
        vcs = GitHubAdapter(settings.GITHUB_TOKEN)

        # `async with` MUST be used: vcs.sandbox(...) is an
        # @asynccontextmanager generator. Manually calling .__aenter__() and
        # keeping only the yielded adapter drops the context-manager object —
        # the GC then closes the generator mid-scan, running its `finally:` →
        # destroy(), tearing the sandbox down before the scan finishes. The
        # `with` block holds the reference for the whole scan and runs the
        # real cleanup via the context manager's __aexit__ on exit.
        async with vcs.sandbox(repo_url, settings.GITHUB_TOKEN) as sandbox:
            state = PipelineState(
                run_id=scan_id,
                user_id="api_user",
                repo_url=repo_url,
                vcs_adapter=sandbox,
                config=PipelineConfig(policy_profile=policy_profile),
            )
            agent = SourceSecurityScanAgent()
            result = await agent._execute(state)

        report = result.get("source_security_report")
        findings = list(report.findings) if report else []

        # AuditReport tracks only critical/high; derive the rest for display.
        sev = lambda s: sum(1 for f in findings if f.get("severity") == s)
        _scans[scan_id].update(
            status="completed",
            findings=findings,
            summary={
                "compliance_passed": bool(report.compliance_passed) if report else False,
                "total": len(findings),
                "critical": report.critical_count if report else sev("CRITICAL"),
                "high": report.high_count if report else sev("HIGH"),
                "medium": sev("MEDIUM"),
                "low": sev("LOW"),
            },
        )
        logger.info(
            "[security-scan] scan %s completed: %d findings", scan_id, len(findings)
        )

    except Exception as exc:
        logger.error("[security-scan] scan %s failed: %s", scan_id, exc, exc_info=True)
        _scans[scan_id].update(status="failed", error=str(exc))


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/run", response_model=ScanRunResponse)
async def start_scan(request: ScanRequest, background_tasks: BackgroundTasks):
    """Start a security scan for a repository.

    Returns immediately with a `scan_id` — poll /status/{scan_id} for the
    findings (a scan takes a few minutes: Trivy downloads its vuln DB and
    Semgrep walks the whole tree).
    """
    repo_url = (request.repo_url or "").strip()
    if not repo_url:
        raise HTTPException(status_code=422, detail="repo_url is required")

    scan_id = str(uuid4())
    _scans[scan_id] = {
        "status": "pending",
        "repo_url": repo_url,
        "summary": None,
        "findings": [],
        "error": None,
    }

    background_tasks.add_task(
        _run_scan, scan_id, repo_url, request.policy_profile or "standard"
    )

    return ScanRunResponse(
        scan_id=scan_id,
        status="pending",
        message=f"Scan started. Poll /api/v1/security-scan/status/{scan_id}",
    )


@router.get("/status/{scan_id}", response_model=ScanStatusResponse)
async def get_scan_status(scan_id: str):
    """Get the current status and findings of a security scan."""
    scan = _scans.get(scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail=f"Scan {scan_id} not found")

    return ScanStatusResponse(
        scan_id=scan_id,
        status=scan["status"],
        repo_url=scan["repo_url"],
        summary=scan.get("summary"),
        findings=scan.get("findings", []),
        error=scan.get("error"),
    )


@router.post("/commit", response_model=CommitFixesResponse)
async def commit_fixes(request: CommitFixesRequest):
    """Apply the approved LLM-proposed fixes and commit them to GitHub.

    Each fix replaces its `before` snippet with `after` in the named file.
    All changes land in a single commit on `branch`, and (by default) a pull
    request is opened. Fixes whose `before` snippet no longer matches the
    current file are reported in `skipped` rather than silently dropped.
    """
    repo_url = (request.repo_url or "").strip()
    if not repo_url:
        raise HTTPException(status_code=422, detail="repo_url is required")
    if not request.fixes:
        raise HTTPException(status_code=422, detail="no fixes provided")

    # Imported lazily — keeps API startup light (see _run_scan above).
    from backend.vcs_adapter.github import GitHubAdapter
    from backend.shared.config import settings

    vcs = GitHubAdapter(settings.GITHUB_TOKEN)
    try:
        result = await vcs.commit_fixes(
            repo_url=repo_url,
            fixes=[f.model_dump() for f in request.fixes],
            branch=request.branch or "nephelix/security-fixes",
            open_pr=request.open_pr,
        )
    except Exception as exc:
        logger.error("[security-scan] commit failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Commit to GitHub failed: {exc}")

    return CommitFixesResponse(**result)
