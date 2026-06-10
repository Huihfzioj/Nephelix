from backend.shared.schemas.pipeline_state import PipelineState


def should_continue_after_source_security(state: PipelineState) -> str:
    report = state.source_security_report
    if report is None:
        return "blocked"
    # compliance_passed already encodes the shared gate: it is False only
    # when there is an UNFIXABLE finding of HIGH/CRITICAL severity. A
    # fixable critical (e.g. a CVE with a published patch) does not block.
    if not report.compliance_passed:
        return "blocked"

    # Both "continue" and "skip" route to cleanup_sandbox; the
    # cloud_selector skip (when preferred_cloud is set) is decided on the
    # cleanup_sandbox → cloud_selector edge by `route_cloud_selector`.
    return "continue"


def route_after_cleanup(state: PipelineState) -> str:
    """Decide what happens AFTER the sandbox is torn down.

    The `blocked` outcome of the source-security scan now routes THROUGH
    `cleanup_sandbox` (so the sandbox is always destroyed) before terminating
    here — rather than jumping straight to END and leaking the container.

    Returns:
        "blocked" → critical security findings: terminate the run
        "proceed" → continue to the extraction-review gate
    """
    return "blocked" if should_continue_after_source_security(state) == "blocked" else "proceed"


def route_after_security(state: PipelineState) -> str:
    """After the human security-review gate, either override (continue despite
    the failed compliance check) or block the run.

    Returns:
        "override" → user accepted the risk: continue to the extraction gate
        "block"    → user followed the recommendation: terminate the run
    """
    return "override" if state.security_override else "block"


def route_cloud_selector(state: PipelineState) -> str:
    """Decide whether the cloud_selector node needs to run at all.

    When the user pinned a cloud in the wizard (`config.preferred_cloud`),
    `cloud_selection` is already seeded from it (see
    `PipelineState._seed_cloud_selection_from_preference`), so running the
    selector would only echo the preference — a pointless node hop.  Skip
    straight to the next stage in that case.  Only run the selector when no
    preference is set, so it can INFER the cloud from the code's SDK usage.

    Returns:
        "skip":  preference set → bypass cloud_selector
        "run":   no preference → run cloud_selector to infer the cloud
    """
    if getattr(state.config, "preferred_cloud", None) is not None:
        return "skip"
    return "run"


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
    # Regenerate to try to clear FIXABLE findings — but bounded by a DEDICATED
    # security-retry counter (iac_generation_attempts is reset by the generator
    # each run, so it could never bound this loop → it ran forever).
    if report.fixable_findings:
        if state.iac_security_retries >= state.iac_max_security_retries:
            return "continue"
        return "retry"
    return "continue"


def route_after_approval(state: PipelineState) -> str:
    return "approved" if state.pr_approved else "rejected"


def route_artifact_step(state: PipelineState) -> str:
    """Decide whether the artifact_generator should run, or be skipped
    because the repo already ships its own deployable artifacts.

    Returns:
        "use_existing" — repo already has Dockerfile(s) AND (K8s manifests
                         OR Helm chart).  Synthesis would overwrite the
                         operator's hand-crafted artifacts, so we adopt
                         them instead and route straight to iac_generator.
        "synthesize"   — the repo is missing one or both pieces; the
                         artifact_generator runs to fill the gap.

    Rationale: existing Dockerfiles + manifests / Helm chart are stronger
    evidence of intent than anything the LLM-driven synthesizer produces.
    Adopting them keeps the operator's choices intact AND saves a slow
    LLM round-trip on every run.
    """
    report = state.architecture_report
    if report is None:
        return "synthesize"
    _has_dockerfile = bool(getattr(report, "has_dockerfile", False))
    _has_k8s = bool(getattr(report, "has_kubernetes_manifests", False))
    _has_helm = bool(getattr(report, "has_helm_chart", False))
    if _has_dockerfile and (_has_k8s or _has_helm):
        return "use_existing"
    return "synthesize"


def route_after_architecture_approval(state: PipelineState) -> str:
    """After the human gate, either reject the run or branch into
    artifact synthesis vs. adoption of existing repo artifacts."""
    if not state.architecture_approved:
        return "rejected"
    return route_artifact_step(state)
