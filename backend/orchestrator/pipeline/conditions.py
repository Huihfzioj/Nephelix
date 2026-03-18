from backend.shared.schemas.pipeline_state import PipelineState

def should_continue_after_qa(state: PipelineState) -> str:
    if state.test_report is None or not state.test_report.all_tests_passed:
        return "blocked"
    return "continue"


def should_continue_after_source_security(state: PipelineState) -> str:
    report = state.source_security_report
    if report is None:
        return "blocked"
    if report.critical_count > 0:
        return "blocked"
    if not report.compliance_passed:
        return "blocked"
    if state.config.preferred_cloud is not None:
        return "skip"
    return "continue"


def should_continue_after_iac_generator(state: PipelineState) -> str:
    """Retry logic is inside the agent. This just checks the outcome."""
    if state.iac_max_attempts == state.iac_generation_attempts:
        return "exhausted"
    if state.iac_output.validation_passed :
        return "continue"


def should_continue_after_iac_security(state: PipelineState) -> str:
    report = state.audit_report
    if report is None:
        return "blocked"
    if report.critical_count > 0:
        return "blocked"
    if not report.compliance_passed:
        return "blocked"
    return "continue"


def route_after_approval(state: PipelineState) -> str:
    return "approved" if state.pr_approved else "rejected"
