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
    should_continue_after_cloud_selector,
    should_continue_after_iac_generator,
    should_continue_after_iac_security,
    route_after_approval,
    route_after_architecture_proposer,
    route_after_architecture_approval,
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
    """Create sandbox once, store in state for parallel branches to share."""
    from backend.vcs_adapter.github import GitHubAdapter
    from backend.shared.config import settings
    
    vcs = GitHubAdapter(settings.GITHUB_TOKEN)
    # Enter the sandbox context and store it in state
    sandbox_context = await vcs.sandbox(state.repo_url, settings.GITHUB_TOKEN).__aenter__()
    
    return {
        "vcs_adapter": sandbox_context,
        "sandbox_created": True
    }


async def cleanup_sandbox(state: PipelineState) -> dict:
    """Destroy sandbox after both parallel branches complete."""
    if state.vcs_adapter:
        try:
            await state.vcs_adapter.__aexit__(None, None, None)
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"[pipeline] sandbox cleanup error: {e}")
    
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


async def set_architecture_rejected(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Proposed deployment architecture rejected."}

async def increment_iac_attempt(state: PipelineState) -> dict:
    """Bumps the attempt counter before retrying IaC generation."""
    return {"iac_generation_attempts": state.iac_generation_attempts + 1}

def build_pipeline() -> StateGraph:
    graph = StateGraph(PipelineState)

    # ── Nodes ─────────────────────────────────────────────────────────────────
    graph.add_node("setup_sandbox",        setup_sandbox)
    graph.add_node("code_intelligence",    code_intelligence.run)
    graph.add_node("source_security_scan", source_security_scan.run)
    graph.add_node("cleanup_sandbox",      cleanup_sandbox)
    graph.add_node("artifact_generator",   artifact_generator.run)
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

    # ── Cleanup sandbox → cloud selector ──────────────────────────────────────
    graph.add_edge("cleanup_sandbox", "cloud_selector")

    # ── Cloud selector → artifact generation (Dockerfile + K8s) ───────────────
    # (skip = preferred cloud already set; both paths still need artifacts.
    #  Edge/SaaS + review-env-var LLM enrichment runs INSIDE
    #  code_intelligence, not as a graph node.)
    graph.add_conditional_edges(
        "cloud_selector",
        should_continue_after_cloud_selector,
        {"continue": "architecture_proposer", "skip": "architecture_proposer"},
    )

    # ── Architecture proposer → optional approval → artifact generator ────────
    # Proposer freezes the deployment decisions BEFORE any synthesis runs,
    # so artifact_generator + iac_generator translate rather than infer.
    graph.add_conditional_edges(
        "architecture_proposer",
        route_after_architecture_proposer,
        {"continue": "artifact_generator", "await_approval": "architecture_approval"},
    )
    graph.add_conditional_edges(
        "architecture_approval",
        route_after_architecture_approval,
        {"approved": "artifact_generator", "rejected": END},
    )

    # ── Artifact generator → IaC (Terraform) generator ────────────────────────
    graph.add_edge("artifact_generator", "iac_generator")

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