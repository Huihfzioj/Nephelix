"""Unit tests for the iac_security → iac_generator remediation-loop routing.

Guards against the regression where the loop was unbounded (it used
iac_generation_attempts, which the generator resets to 0 every run).
"""
from backend.orchestrator.pipeline.conditions import (
    should_continue_after_iac_security,
    should_continue_after_iac_generator,
)
from backend.shared.schemas.pipeline_state import (
    PipelineState, PipelineConfig, AuditReport, IaCOutput,
)


def _state(**kw) -> PipelineState:
    return PipelineState(run_id="r", user_id="u", repo_url="x",
                         config=PipelineConfig(), **kw)


def _audit(passed=True, fixable=0):
    return AuditReport(compliance_passed=passed,
                       fixable_findings=[{"i": i} for i in range(fixable)])


# ── should_continue_after_iac_security ────────────────────────────────────────

def test_blocked_when_no_report():
    assert should_continue_after_iac_security(_state(audit_report=None)) == "blocked"


def test_blocked_when_compliance_failed():
    s = _state(audit_report=_audit(passed=False, fixable=3))
    assert should_continue_after_iac_security(s) == "blocked"


def test_retry_while_under_cap():
    s = _state(audit_report=_audit(fixable=5), iac_security_retries=0,
               iac_max_security_retries=2)
    assert should_continue_after_iac_security(s) == "retry"
    s.iac_security_retries = 1
    assert should_continue_after_iac_security(s) == "retry"


def test_continue_when_cap_reached():
    s = _state(audit_report=_audit(fixable=5), iac_security_retries=2,
               iac_max_security_retries=2)
    # Bounded — stops looping even though fixable findings remain.
    assert should_continue_after_iac_security(s) == "continue"


def test_continue_when_no_fixable_findings():
    s = _state(audit_report=_audit(fixable=0), iac_security_retries=0)
    assert should_continue_after_iac_security(s) == "continue"


# ── should_continue_after_iac_generator ───────────────────────────────────────

def test_generator_continue_on_valid_output():
    s = _state(iac_output=IaCOutput(validation_passed=True),
               iac_generation_attempts=0, iac_max_attempts=3)
    assert should_continue_after_iac_generator(s) == "continue"


def test_generator_exhausted_when_none_or_failed():
    assert should_continue_after_iac_generator(_state(iac_output=None)) == "exhausted"
    s = _state(iac_output=IaCOutput(validation_passed=False))
    assert should_continue_after_iac_generator(s) == "exhausted"


def test_generator_exhausted_at_attempt_cap():
    s = _state(iac_output=IaCOutput(validation_passed=True),
               iac_generation_attempts=3, iac_max_attempts=3)
    assert should_continue_after_iac_generator(s) == "exhausted"
