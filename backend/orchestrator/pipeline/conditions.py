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
    
    # Both "continue" and "skip" route to cleanup_sandbox in parallel architecture
    # The skip decision (if preferred_cloud is set) will be checked at cloud_selector
    return "continue"


def should_continue_after_cloud_selector(state: PipelineState) -> str:
    """Check if cloud selection completed or should be skipped.
    
    Returns:
        "continue": Cloud selected, proceed to IaC generator
        "skip": User has preferred cloud, skip to IaC generator directly
    """
    if state.config.preferred_cloud is not None:
        return "skip"
    return "continue"


def should_continue_after_iac_generator(state: PipelineState) -> str:
    """Retry logic is inside the agent. This just checks the outcome."""
    if state.iac_exhausted or state.iac_generation_attempts >= state.iac_max_attempts:
        return "exhausted"
    if state.iac_output is None:
        return "exhausted"
    if state.iac_output.validation_passed:
        return "continue"
    return "exhausted"


def should_continue_after_iac_security(state: PipelineState) -> str:
    report = state.audit_report
    if report is None:
        return "blocked"
    if not report.compliance_passed:
        return "blocked"
    if report.fixable_findings:
        if state.iac_generation_attempts >= state.iac_max_attempts:
            return "continue"
        return "retry"
    return "continue"


def route_after_approval(state: PipelineState) -> str:
    return "approved" if state.pr_approved else "rejected"
