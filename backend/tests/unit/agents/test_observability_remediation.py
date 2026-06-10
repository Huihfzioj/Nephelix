"""Unit tests for the observability remediation layer (design doc phase 5).

Covers `prompts.py` (transient classification, deterministic fallback, LLM
response parsing, and the LLM-with-guard decision) and `actions.py` (the
bounded retry/rollback/abort effects) with terraform calls mocked.
"""
import pytest

from backend.orchestrator.agents.observability import actions, prompts, tools
from backend.shared.schemas.pipeline_state import DeploymentReport, DeploymentStatus


# ── prompts.classify_transient ────────────────────────────────────────────
@pytest.mark.parametrize("err", [
    "Error: rate limit exceeded (429)",
    "operation timed out after 60s",
    "Error acquiring the state lock",
    "resource still creating, eventual consistency",
])
def test_transient_errors_detected(err):
    assert prompts.classify_transient(err) is True


@pytest.mark.parametrize("err", [
    "AuthorizationFailed: client is not authorized",
    "QuotaExceeded: insufficient regional vCPU quota",
    "A resource with that name already exists",
])
def test_permanent_errors_not_transient(err):
    assert prompts.classify_transient(err) is False


def test_permanent_wins_over_transient():
    # contains both "timeout" (transient) and "unauthorized" (permanent)
    assert prompts.classify_transient("unauthorized after timeout") is False


# ── prompts.deterministic_decision ────────────────────────────────────────
def test_deterministic_retries_transient_with_attempts_left():
    d = prompts.deterministic_decision(error="throttled", attempt=1, max_attempts=2)
    assert d["action"] == "retry"
    assert d["source"] == "deterministic"


def test_deterministic_rollback_when_no_attempts_left():
    d = prompts.deterministic_decision(error="throttled", attempt=2, max_attempts=2)
    assert d["action"] == "rollback"


def test_deterministic_rollback_on_permanent_error():
    d = prompts.deterministic_decision(error="unauthorized", attempt=1, max_attempts=2)
    assert d["action"] == "rollback"


# ── prompts.parse_decision ────────────────────────────────────────────────
def test_parse_plain_json():
    d = prompts.parse_decision('{"action": "rollback", "reason": "perm error"}')
    assert d["action"] == "rollback"
    assert d["source"] == "llm"


def test_parse_json_in_code_fence_and_prose():
    text = 'Sure!\n```json\n{"action":"retry","reason":"throttled"}\n```\n'
    d = prompts.parse_decision(text)
    assert d["action"] == "retry"


def test_parse_rejects_unknown_action():
    assert prompts.parse_decision('{"action": "nuke", "reason": "x"}') is None


def test_parse_rejects_non_json():
    assert prompts.parse_decision("no json here") is None
    assert prompts.parse_decision("") is None


# ── prompts.decide_remediation ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_decide_without_llm_uses_deterministic():
    d = await prompts.decide_remediation(error="throttled", attempt=1, max_attempts=2)
    assert d["source"] == "deterministic"
    assert d["action"] == "retry"


@pytest.mark.asyncio
async def test_decide_uses_valid_llm_answer():
    async def llm(system, user):
        return '{"action": "abort", "reason": "leave for debugging"}'
    d = await prompts.decide_remediation(
        error="weird", attempt=1, max_attempts=2, llm_call=llm)
    assert d["action"] == "abort"
    assert d["source"] == "llm"


@pytest.mark.asyncio
async def test_decide_guards_retry_with_no_attempts_left():
    async def llm(system, user):
        return '{"action": "retry", "reason": "try again"}'
    d = await prompts.decide_remediation(
        error="x", attempt=2, max_attempts=2, llm_call=llm)
    assert d["action"] == "rollback"        # overridden by the guard
    assert d["source"] == "llm+guard"


@pytest.mark.asyncio
async def test_decide_falls_back_when_llm_raises():
    async def llm(system, user):
        raise RuntimeError("groq down")
    d = await prompts.decide_remediation(
        error="throttled", attempt=1, max_attempts=2, llm_call=llm)
    assert d["source"] == "deterministic"


@pytest.mark.asyncio
async def test_decide_falls_back_on_garbage_llm():
    async def llm(system, user):
        return "I think you should maybe retry?"
    d = await prompts.decide_remediation(
        error="unauthorized", attempt=1, max_attempts=2, llm_call=llm)
    assert d["source"] == "deterministic"
    assert d["action"] == "rollback"


# ── actions ───────────────────────────────────────────────────────────────
def _ctx():
    report = DeploymentReport(cloud="azure", status=DeploymentStatus.DEPLOYING)
    events = []
    ctx = actions.RemediationContext(
        workspace="/tmp/ws", env={}, report=report,
        event=lambda kind, detail="": events.append((kind, detail)), run_id="r1")
    return ctx, events


def test_retry_apply_emits_started_then_remediation(monkeypatch):
    monkeypatch.setattr(tools, "tf_apply",
                        lambda *a, **k: tools.TfResult(ok=True, returncode=0))
    ctx, events = _ctx()
    actions.retry_apply(ctx, attempt=1, timeout=10)
    actions.retry_apply(ctx, attempt=2, timeout=10)
    kinds = [k for k, _ in events]
    assert kinds == ["apply_started", "remediation"]


def test_record_success_marks_live(monkeypatch):
    monkeypatch.setattr(tools, "tf_resource_count", lambda *a, **k: 7)
    monkeypatch.setattr(tools, "tf_outputs", lambda *a, **k: {"url": "http://x"})
    ctx, events = _ctx()
    actions.record_success(ctx)
    assert ctx.report.status == DeploymentStatus.LIVE
    assert ctx.report.applied is True
    assert ctx.report.resources_created == 7
    assert ctx.report.outputs == {"url": "http://x"}
    assert ctx.report.health_passed is True
    assert ("live", "infrastructure provisioned") in events


def test_rollback_success(monkeypatch):
    monkeypatch.setattr(tools, "tf_destroy",
                        lambda *a, **k: tools.TfResult(ok=True, returncode=0))
    ctx, events = _ctx()
    assert actions.rollback(ctx, timeout=10) is True
    assert ctx.report.status == DeploymentStatus.ROLLED_BACK
    assert "destroy" in ctx.report.remediations


def test_rollback_failure_marks_failed(monkeypatch):
    monkeypatch.setattr(tools, "tf_destroy",
                        lambda *a, **k: tools.TfResult(ok=False, returncode=1,
                                                       stderr="locked"))
    ctx, events = _ctx()
    assert actions.rollback(ctx, timeout=10) is False
    assert ctx.report.status == DeploymentStatus.FAILED


def test_abort_preserves_state_and_flags_failed():
    ctx, events = _ctx()
    actions.abort(ctx, "non-transient error")
    assert ctx.report.status == DeploymentStatus.FAILED
    assert ctx.report.error == "non-transient error"
    assert "abort" in ctx.report.remediations
