"""Bounded remediation actions for the deploy → observe → remediate loop.

These are the higher-level, composable steps the loop can take after an apply
or health failure (design doc §3 `actions.py`). Each action is **idempotent
w.r.t. the run**, records a `DeploymentEvent` on the report, and NEVER raises —
a remediation that itself fails downgrades the status rather than crashing the
stage. The catalogue is deliberately tiny and fixed: the LLM (`prompts.py`)
only ever *selects* from {retry, rollback, abort}; it cannot invent new steps.

The loop in `agent.py` owns the iteration/bounds; this module owns the effect
of each chosen action.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from backend.orchestrator.agents.observability import tools
from backend.shared.schemas.pipeline_state import DeploymentReport, DeploymentStatus

# Loop bounds (the "guarded" part of the design — no infinite apply/destroy
# churn). Kept here so the loop and the actions agree on the same caps.
MAX_APPLY_ATTEMPTS = 2     # initial apply + at most one transient retry
MAX_REMEDIATIONS = 3       # total remediation decisions acted on


@dataclass
class RemediationContext:
    """Everything an action needs to act on one run's deploy. No credentials
    are stored on the report or events — only `env` (process-local) carries
    them, and it is never serialized."""
    workspace: str
    env: dict
    report: DeploymentReport
    event: Callable[[str, str], None]
    run_id: str = ""


def retry_apply(ctx: RemediationContext, *, attempt: int, timeout: int) -> tools.TfResult:
    """(Re)run `terraform apply`. `attempt == 1` is the initial apply; later
    attempts are the *retry* remediation for a transient failure. Returns the
    raw TfResult — the caller decides what the outcome means."""
    if attempt <= 1:
        ctx.event("apply_started", "terraform apply (real)")
    else:
        ctx.event("remediation", f"retry apply (attempt {attempt})")
    return tools.tf_apply(ctx.workspace, ctx.env, timeout=timeout)


def record_success(ctx: RemediationContext) -> None:
    """Populate the report from a successful apply and mark it LIVE. Reads the
    resource count + non-sensitive outputs from state. Idempotent — safe to call
    again on a re-apply."""
    r = ctx.report
    r.applied = True
    r.resources_created = tools.tf_resource_count(ctx.workspace, ctx.env)
    r.outputs = tools.tf_outputs(ctx.workspace, ctx.env)
    r.health_passed = True            # infrastructure provisioned
    r.status = DeploymentStatus.LIVE
    r.error = None
    ctx.event("apply_succeeded", f"{r.resources_created} resources in state")
    ctx.event("live", "infrastructure provisioned")


def rollback(ctx: RemediationContext, *, timeout: int) -> bool:
    """`terraform destroy` this run's state so a failed apply doesn't leave
    orphaned, billable infra. On success → ROLLED_BACK; if destroy itself fails,
    the resources are stuck → FAILED with a clear manual-cleanup message.
    Returns True when the destroy succeeded."""
    r = ctx.report
    r.applied = True   # an apply ran (and at least partially created resources)
    dest = tools.tf_destroy(ctx.workspace, ctx.env, timeout=timeout)
    if dest.ok:
        r.status = DeploymentStatus.ROLLED_BACK
        if "destroy" not in r.remediations:
            r.remediations.append("destroy")
        ctx.event("rolled_back", "destroyed partially-created resources")
        return True
    r.status = DeploymentStatus.FAILED
    ctx.event("aborted", f"rollback (destroy) FAILED — manual cleanup needed: {dest.tail}")
    return False


def abort(ctx: RemediationContext, reason: str) -> None:
    """Stop without destroying — leave the state for manual inspection. Used
    when the failure is judged non-transient and worth preserving for debugging
    rather than tearing down."""
    r = ctx.report
    r.status = DeploymentStatus.FAILED
    if not r.error:
        r.error = reason
    if "abort" not in r.remediations:
        r.remediations.append("abort")
    ctx.event("aborted", reason)
