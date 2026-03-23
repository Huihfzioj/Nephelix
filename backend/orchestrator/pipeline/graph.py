from langgraph.graph import END, StateGraph

from backend.orchestrator.agents.code_intelligence.agent import CodeIntelligenceAgent
from backend.orchestrator.agents.iac_generator.agent import IacGeneratorAgent
from backend.orchestrator.agents.security_compliance.agent import SecurityAndComplianceAgent
from backend.orchestrator.agents.qa_testing.agent import QATestingAgent
from backend.orchestrator.agents.cloud_selector.agent import CloudSelectorAgent
from backend.orchestrator.agents.observability.agent import ObservabilityAgent
from backend.orchestrator.agents.finops.agent import FinOpsAgent
from backend.orchestrator.agents.migration.agent import MigrationAgent
from backend.shared.schemas.pipeline_state import PipelineState
from backend.shared.schemas.pipeline_state import AgentLog
from backend.orchestrator.pipeline.conditions import (
    should_continue_after_qa,
    should_continue_after_source_security,
    should_continue_after_iac_generator,
    should_continue_after_iac_security,
    route_after_approval,
)
code_intelligence = CodeIntelligenceAgent()
iac_generator = IacGeneratorAgent()
security_compliance = SecurityAndComplianceAgent()
qa_testing          = QATestingAgent()
cloud_selector      = CloudSelectorAgent()
observability       = ObservabilityAgent()
finops              = FinOpsAgent()
migration           = MigrationAgent()
# Passthrough nodes for optional agents
async def human_approval_gate(state: PipelineState) -> dict:
    """Pipeline pauses here — resumes on PR merge webhook."""
    return {"status": "awaiting_approval"}


async def set_blocked(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Blocked by critical security findings."}


async def set_rejected(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Pull request rejected."}

async def increment_iac_attempt(state: PipelineState) -> dict:
    """Bumps the attempt counter before retrying IaC generation."""
    return {"iac_generation_attempts": state.iac_generation_attempts + 1}

def build_pipeline() -> StateGraph:
    graph = StateGraph(PipelineState)

    # ── Nodes ─────────────────────────────────────────────────────────────────
    graph.add_node("code_intelligence",    code_intelligence.run)
    graph.add_node("qa_testing",           qa_testing.run)
    graph.add_node("source_security_scan", security_compliance.run)
    graph.add_node("iac_generator",        iac_generator.run)
    graph.add_node("iac_security_scan",    security_compliance.run)
    graph.add_node("cloud_selector",       cloud_selector.run)
    graph.add_node("human_approval",       human_approval_gate)
    graph.add_node("observability",        observability.run)
    graph.add_node("finops",               finops.run)

    graph.set_entry_point("code_intelligence")

    
    graph.add_edge("code_intelligence", "qa_testing")

    graph.add_conditional_edges(
        "qa_testing",
        should_continue_after_qa,
        {
            "continue": "source_security_scan",
            "blocked":  END,
        }
    )

    # ── After IaC validation: optional cloud selector ─────────────────────────
    graph.add_conditional_edges(
        "source_security_scan",
        should_continue_after_source_security,
        {"continue": "cloud_selector", "skip": "iac_generator", "blocked": END},
    )
    graph.add_edge("cloud_selector", "iac_generator")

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