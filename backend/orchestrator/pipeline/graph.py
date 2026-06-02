from langgraph.graph import END, StateGraph

from backend.orchestrator.agents.code_intelligence.agent import CodeIntelligenceAgent
from backend.orchestrator.agents.iac_generator.agent import IacGeneratorAgent
from backend.orchestrator.agents.security_compliance.agent import SecurityAndComplianceAgent
from backend.orchestrator.agents.source_security_scan.agent import SourceSecurityScanAgent
from backend.orchestrator.agents.artifact_generator.agent import ArtifactGeneratorAgent
from backend.orchestrator.agents.cloud_selector.agent import CloudSelectorAgent
from backend.orchestrator.agents.architecture_proposer.agent import ArchitectureProposerAgent
from backend.orchestrator.agents.observability.agent import ObservabilityAgent
from backend.orchestrator.agents.finops.agent import FinOpsAgent
from backend.orchestrator.agents.migration.agent import MigrationAgent
from backend.shared.schemas.pipeline_state import PipelineState
from backend.shared.schemas.pipeline_state import AgentLog
from backend.orchestrator.pipeline.conditions import (
    should_continue_after_source_security,
    route_cloud_selector,
    should_continue_after_iac_generator,
    should_continue_after_iac_security,
    route_after_approval,
    route_after_architecture_proposer,
    route_after_architecture_approval,
    route_artifact_step,
)
code_intelligence = CodeIntelligenceAgent()
iac_generator = IacGeneratorAgent()
security_compliance = SecurityAndComplianceAgent()
source_security_scan = SourceSecurityScanAgent()
artifact_generator  = ArtifactGeneratorAgent()
cloud_selector      = CloudSelectorAgent()
architecture_proposer = ArchitectureProposerAgent()
observability       = ObservabilityAgent()
finops              = FinOpsAgent()
migration           = MigrationAgent()

# ── Sandbox lifecycle nodes ───────────────────────────────────────────────────

async def setup_sandbox(state: PipelineState) -> dict:
    """Create sandbox once, store in state for parallel branches to share.

    IMPORTANT: this used to call `await vcs.sandbox(...).__aenter__()` and
    rely on `cleanup_sandbox` to call `__aexit__`.  That had a Python
    lifetime bug: the `_AsyncGeneratorContextManager` returned by
    `vcs.sandbox()` only lived as a temporary expression — once we
    extracted its yielded value, the CM had no remaining references and
    Python garbage-collected it.  GC ran the generator's `finally:`
    block, which calls `vcs.destroy()` — tearing down the container
    seconds after we opened it, BEFORE source_security_scan could touch
    it ("Cannot access sandbox: no active container").

    Fix: inline the three lifecycle steps (ensure_resource_group / clone
    / verify) directly so there's no async context manager hanging
    around.  Teardown is `vcs.destroy()` in cleanup_sandbox.
    """
    import logging
    from backend.vcs_adapter.github import GitHubAdapter
    from backend.shared.config import settings

    log = logging.getLogger(__name__)
    vcs = GitHubAdapter(settings.GITHUB_TOKEN)

    vcs.ensure_resource_group()
    if not vcs.clone(state.repo_url, settings.GITHUB_TOKEN):
        raise RuntimeError(f"Failed to clone repository {state.repo_url}")
    if not vcs.verify():
        # Best-effort destroy so a partial sandbox isn't left running.
        try:
            vcs.destroy()
        except Exception as exc:
            log.warning("[pipeline] partial sandbox destroy after verify-fail: %s", exc)
        raise RuntimeError("Sandbox verification failed after clone")

    log.info("[pipeline] sandbox ready (container=%s)", vcs.container_name)
    return {
        "vcs_adapter": vcs,
        "sandbox_created": True,
    }


async def cleanup_sandbox(state: PipelineState) -> dict:
    """Destroy sandbox after both parallel branches complete.

    Calls `vcs.destroy()` directly — pairs with the inline lifecycle
    setup in `setup_sandbox`.  Failures are logged but swallowed so a
    teardown blip doesn't fail the whole pipeline.
    """
    import logging
    log = logging.getLogger(__name__)

    if state.vcs_adapter:
        try:
            state.vcs_adapter.destroy()
            log.info(
                "[pipeline] sandbox destroyed (container=%s)",
                getattr(state.vcs_adapter, "container_name", "?"),
            )
        except Exception as e:
            log.error("[pipeline] sandbox cleanup error: %s", e, exc_info=True)

    return {"sandbox_created": False}


# Passthrough nodes for optional agents
async def human_approval_gate(state: PipelineState) -> dict:
    """Pipeline pauses here — resumes on PR merge webhook."""
    return {"status": "awaiting_approval"}


async def set_blocked(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Blocked by critical security findings."}


async def set_rejected(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Pull request rejected."}


async def architecture_approval_gate(state: PipelineState) -> dict:
    """Pause point — the frontend reviews `proposed_architecture` and either
    flips `architecture_approved=True` (optionally with edits) or rejects."""
    return {"status": "awaiting_approval"}


async def use_existing_artifacts(state: PipelineState) -> dict:
    """Adopt deployable artifacts the repo already ships, bypassing the
    artifact_generator entirely.

    Triggered by `route_after_architecture_*` when the architecture report
    indicates `has_dockerfile` AND (`has_kubernetes_manifests` OR
    `has_helm_chart`).  Building IaCOutput from existing artifacts keeps
    operator intent intact and skips a slow LLM-driven synthesis pass.

    Reads from `state.architecture_report`:
      * `kubernetes_manifests` — {basename: yaml_content} populated by
        code_intelligence._load_existing_k8s_manifests when the repo
        ships its own manifests
      * Dockerfile content per service is intentionally NOT read here —
        the iac_generator already inspects `report.has_dockerfile` and
        per-service Dockerfile paths when constructing image builds; we
        don't need to inline the bytes.
    """
    import logging
    from backend.shared.schemas.pipeline_state import IaCOutput

    log = logging.getLogger(__name__)
    report = state.architecture_report

    prev = state.iac_output or IaCOutput()
    k8s_manifests: dict[str, str] = {}
    helm_chart: dict[str, str] = {}

    if report is not None:
        raw_k8s = getattr(report, "kubernetes_manifests", None) or {}
        if isinstance(raw_k8s, dict):
            # When the repo ships a Helm chart, the manifest content is
            # Helm-templated YAML (`{{ .Values.X }}`).  Route those to
            # `helm_chart` so downstream consumers know they need
            # rendering via `helm template`.  Heuristic: any file whose
            # content includes `{{ ` is a Helm template; a plain
            # apiVersion/kind YAML is a concrete manifest.
            for fname, content in raw_k8s.items():
                cs = str(content)
                if "{{ " in cs or "{{- " in cs or "{{." in cs:
                    helm_chart[fname] = cs
                else:
                    k8s_manifests[fname] = cs

    out = IaCOutput(
        dockerfiles=prev.dockerfiles,        # nothing to add — iac_generator
        dockerfile=prev.dockerfile,           #   reads dockerfile_path directly
        k8s_manifests=k8s_manifests or prev.k8s_manifests,
        helm_chart=helm_chart or prev.helm_chart,
        terraform_files=prev.terraform_files,
        terraform_script=prev.terraform_script,
        validation_passed=prev.validation_passed,
    )

    log.info(
        "[pipeline] use_existing_artifacts: adopted %d K8s manifest(s) + "
        "%d Helm template(s) from repo, skipping artifact_generator",
        len(k8s_manifests), len(helm_chart),
    )
    return {"iac_output": out}


async def set_architecture_rejected(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Proposed deployment architecture rejected."}

async def increment_iac_attempt(state: PipelineState) -> dict:
    """Bumps the attempt counter before retrying IaC generation."""
    return {"iac_generation_attempts": state.iac_generation_attempts + 1}

def build_tail_pipeline() -> StateGraph:
    """The "post-architecture-approval" portion of the pipeline.

    Starts at `artifact_generator` (the first node downstream of the
    architecture gate) and runs through to `finops`.  Used by the
    `/architecture-approval/{run_id}` endpoint to resume the wizard's
    Step 3 → Step 4 transition after the user validates the proposed
    architecture.

    Why a separate graph: the main `build_pipeline` graph routes via
    `architecture_approval` → END when `architecture_approved` is False.
    To continue from there in vanilla LangGraph without checkpointing we
    just invoke a graph whose entry point is `artifact_generator`,
    passing the same `PipelineState` we paused on (with
    `architecture_approved=True` set).
    """
    graph = StateGraph(PipelineState)

    graph.add_node("artifact_generator",     artifact_generator.run)
    graph.add_node("use_existing_artifacts", use_existing_artifacts)
    graph.add_node("iac_generator",          iac_generator.run)
    graph.add_node("iac_security_scan",      security_compliance.run)
    graph.add_node("human_approval",         human_approval_gate)
    graph.add_node("observability",          observability.run)
    graph.add_node("finops",                 finops.run)

    # Conditional entry: same artifact gating as the main pipeline so a
    # resumed run (post-approval) doesn't synthesize new Dockerfiles /
    # manifests when the repo already ships them.
    graph.set_conditional_entry_point(
        route_artifact_step,
        {
            "synthesize":   "artifact_generator",
            "use_existing": "use_existing_artifacts",
        },
    )

    graph.add_edge("artifact_generator",     "iac_generator")
    graph.add_edge("use_existing_artifacts", "iac_generator")
    graph.add_conditional_edges(
        "iac_generator",
        should_continue_after_iac_generator,
        {"continue": "iac_security_scan", "exhausted": END},
    )
    graph.add_conditional_edges(
        "iac_security_scan",
        should_continue_after_iac_security,
        {"continue": "human_approval", "retry": "iac_generator", "exhausted": END},
    )
    graph.add_conditional_edges(
        "human_approval",
        route_after_approval,
        {"approved": "observability", "rejected": END},
    )
    graph.add_edge("observability", "finops")
    graph.add_edge("finops",        END)

    return graph.compile()


def build_pipeline() -> StateGraph:
    graph = StateGraph(PipelineState)

    # ── Nodes ─────────────────────────────────────────────────────────────────
    graph.add_node("setup_sandbox",        setup_sandbox)
    graph.add_node("code_intelligence",    code_intelligence.run)
    graph.add_node("source_security_scan", source_security_scan.run)
    graph.add_node("cleanup_sandbox",      cleanup_sandbox)
    graph.add_node("artifact_generator",   artifact_generator.run)
    graph.add_node("use_existing_artifacts", use_existing_artifacts)
    graph.add_node("iac_generator",        iac_generator.run)
    graph.add_node("iac_security_scan",    security_compliance.run)
    graph.add_node("cloud_selector",       cloud_selector.run)
    graph.add_node("architecture_proposer", architecture_proposer.run)
    graph.add_node("architecture_approval", architecture_approval_gate)
    graph.add_node("human_approval",       human_approval_gate)
    graph.add_node("observability",        observability.run)
    graph.add_node("finops",               finops.run)

    graph.set_entry_point("setup_sandbox")

    # ── Sandbox setup → two parallel branches ──────────────────────────────────
    # Branch 1: Code analysis
    graph.add_edge("setup_sandbox", "code_intelligence")
    graph.add_edge("code_intelligence", "cleanup_sandbox")

    # Branch 2: Source security scan (parallel with code analysis)
    graph.add_edge("setup_sandbox", "source_security_scan")

    # ── Source security scan → convergence at cleanup_sandbox ─────────────────
    graph.add_conditional_edges(
        "source_security_scan",
        should_continue_after_source_security,
        {"continue": "cleanup_sandbox", "skip": "cleanup_sandbox", "blocked": END},
    )

    # ── Cleanup sandbox → (cloud selector | skip) → architecture proposer ─────
    # The cloud_selector node is SKIPPED entirely when the user pinned a
    # cloud in the wizard: `cloud_selection` is already seeded from
    # `config.preferred_cloud` (PipelineState validator), so the selector
    # would only echo it.  Skipping saves a node hop and any future
    # selector cost.  When no preference is set, the selector RUNS to
    # infer the cloud from the code's detected SDK usage.  Both paths
    # converge on architecture_proposer (which requires cloud_selection —
    # satisfied either by the seed or by the selector).
    graph.add_conditional_edges(
        "cleanup_sandbox",
        route_cloud_selector,
        {"run": "cloud_selector", "skip": "architecture_proposer"},
    )
    graph.add_edge("cloud_selector", "architecture_proposer")

    # ── Architecture proposer → optional approval → artifact generator ────────
    # Proposer freezes the deployment decisions BEFORE any synthesis runs,
    # so artifact_generator + iac_generator translate rather than infer.
    # Three-way routing — both proposer-continue and approval-approved
    # paths go through the same "synthesize vs use-existing" decision.
    # Skipping artifact_generator when the repo already ships Dockerfile
    # + (K8s manifests OR Helm chart) saves a slow LLM round-trip and
    # preserves the operator's hand-written artifacts verbatim.
    graph.add_conditional_edges(
        "architecture_proposer",
        route_after_architecture_proposer,
        {
            "synthesize":     "artifact_generator",
            "use_existing":   "use_existing_artifacts",
            "await_approval": "architecture_approval",
        },
    )
    graph.add_conditional_edges(
        "architecture_approval",
        route_after_architecture_approval,
        {
            "synthesize":   "artifact_generator",
            "use_existing": "use_existing_artifacts",
            "rejected":     END,
        },
    )

    # ── Both artifact paths converge at iac_generator ─────────────────────────
    graph.add_edge("artifact_generator",     "iac_generator")
    graph.add_edge("use_existing_artifacts", "iac_generator")

    # ── iac_generator → exhausted or iac security ────────────────────────────
    graph.add_conditional_edges(
        "iac_generator",
        should_continue_after_iac_generator,
        {"continue": "iac_security_scan", "exhausted": END},
    )

    # ── iac_security_scan → blocked or human approval ────────────────────────
    graph.add_conditional_edges(
        "iac_security_scan",
        should_continue_after_iac_security,
        {"continue": "human_approval", "retry": "iac_generator", "exhausted": END},
    )

    # ── human_approval → approved or rejected ────────────────────────────────
    graph.add_conditional_edges(
        "human_approval",
        route_after_approval,
        {"approved": "observability", "rejected": END},
    )

    # ── post-deployment ───────────────────────────────────────────────────────
    graph.add_edge("observability", "finops")
    graph.add_edge("finops",        END)

    return graph.compile()

if __name__ == "__main__":
    graph = build_pipeline()
    
    # Method 1: Mermaid diagram (ASCII/Markdown format)
    mermaid_graph = graph.get_graph().draw_mermaid()
    
    with open("pipeline_graph.md", "w") as f:
        f.write("```mermaid\n")
        f.write(mermaid_graph)
        f.write("\n```")
    
    print("Mermaid diagram saved to pipeline_graph.md")
    
    # Method 2: PNG image (requires PIL/Pillow)
    try:
        mermaid_png = graph.get_graph().draw_mermaid_png()
        with open("pipeline_graph.png", "wb") as f:
            f.write(mermaid_png)
        print("PNG image saved to pipeline_graph.png")
    except Exception as e:
        print(f"PNG generation failed (install 'pillow'): {e}")