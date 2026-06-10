import asyncio
import logging
import os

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
from backend.shared.schemas.pipeline_state import PipelineState
from backend.orchestrator.pipeline.conditions import (
    should_continue_after_source_security,
    route_after_cleanup,
    route_after_security,
    route_cloud_selector,
    should_continue_after_iac_generator,
    should_continue_after_iac_security,
    route_after_approval,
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

logger = logging.getLogger(__name__)


def _threaded(agent):
    """Run an agent's `run()` in its OWN thread + event loop.

    The two branches that fan out from `setup_sandbox` (code_intelligence and
    source_security_scan) both do synchronous Azure SDK / subprocess work (open
    a sandbox, clone, container `exec`) *directly* on the event loop. On a
    single shared loop, whenever one is inside such a blocking call the other
    can't progress — so they serialise despite the parallel edges.

    Giving each branch a dedicated worker thread (each with its own loop via
    `asyncio.run`) lets the blocking sections overlap: threads release the GIL
    during the underlying I/O (HTTP to Azure, subprocess), so the two agents
    truly run at the same time. They write disjoint state keys
    (architecture_report vs source_security_report), so there's no contention.
    """
    async def _node(state):
        return await asyncio.to_thread(lambda: asyncio.run(agent.run(state)))
    _node.__name__ = f"threaded_{agent.name}"
    return _node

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
    from backend.shared.sandbox_registry import set_sandbox
    from backend.api.services.vcs_credentials import resolve_github_token

    log = logging.getLogger(__name__)
    # Use the GitHub token the operator selected for this run (from the run
    # owner's Key Vault); falls back to the process-wide default when none was
    # picked or the vault isn't reachable.
    token = resolve_github_token(
        getattr(state, "user_id", "") or "",
        getattr(state, "org_id", "") or "",
        getattr(getattr(state, "config", None), "github_token_ref", "") or "",
    )
    vcs = GitHubAdapter(token)

    vcs.ensure_resource_group()
    if not vcs.clone(state.repo_url, token):
        raise RuntimeError(f"Failed to clone repository {state.repo_url}")
    if not vcs.verify():
        # Best-effort destroy so a partial sandbox isn't left running.
        try:
            vcs.destroy()
        except Exception as exc:
            log.warning("[pipeline] partial sandbox destroy after verify-fail: %s", exc)
        raise RuntimeError("Sandbox verification failed after clone")

    log.info("[pipeline] sandbox ready (container=%s)", vcs.container_name)
    # The live adapter is NOT serialisable, so it MUST NOT go into the
    # checkpointed state. Stash it in the process-local registry keyed by
    # run_id; the parallel branches + cleanup look it up from there.
    set_sandbox(state.run_id, vcs)
    return {"sandbox_created": True}


async def cleanup_sandbox(state: PipelineState) -> dict:
    """Destroy sandbox after both parallel branches complete.

    Pops the handle from the registry and calls `vcs.destroy()` — pairs with
    the inline lifecycle setup in `setup_sandbox`.  Failures are logged but
    swallowed so a teardown blip doesn't fail the whole pipeline.
    """
    import logging
    from backend.shared.sandbox_registry import pop_sandbox
    log = logging.getLogger(__name__)

    vcs = pop_sandbox(state.run_id)
    if vcs:
        try:
            vcs.destroy()
            log.info(
                "[pipeline] sandbox destroyed (container=%s)",
                getattr(vcs, "container_name", "?"),
            )
        except Exception as e:
            log.error("[pipeline] sandbox cleanup error: %s", e, exc_info=True)

    return {"sandbox_created": False}


# ── Approval gates ────────────────────────────────────────────────────────────
# These are no-op passthroughs.  The pipeline is compiled with
# `interrupt_before=[<gate>]`, so LangGraph's checkpointer pauses the run
# BEFORE the gate node executes and persists the state.  The API resumes by
# setting the decision flag (`architecture_approved` / `pr_approved`) via
# `aupdate_state` and re-invoking `astream(None, cfg)`; the gate node then
# runs (doing nothing) and the conditional edge routes on that flag.
async def human_approval_gate(state: PipelineState) -> dict:
    """No-op — the deploy decision pause is the `interrupt_before` on this node."""
    return {}


async def set_blocked(state: PipelineState) -> dict:
    # Terminal node for the security-BLOCK path. Sets a distinct 'blocked'
    # status; the human error/reason is set on the state by the caller
    # (security-approval endpoint) BEFORE resuming, so we don't overwrite it
    # here — only fall back to a generic reason when none was provided.
    return {
        "status": "blocked",
        "error": state.error or "Blocked by critical security findings.",
    }


async def set_rejected(state: PipelineState) -> dict:
    return {"status": "failed", "error": "Pull request rejected."}


async def architecture_approval_gate(state: PipelineState) -> dict:
    """No-op — the architecture review pause is the `interrupt_before` on this node."""
    return {}


async def extraction_approval_gate(state: PipelineState) -> dict:
    """No-op — the extraction review pause (verify code_intelligence facts) is
    the `interrupt_before` on this node. Runs BEFORE cloud selection / proposal
    so nothing builds on unverified facts."""
    return {}


async def security_approval_gate(state: PipelineState) -> dict:
    """No-op — the security review pause is the `interrupt_before` on this node.
    Reached ONLY when the source-security compliance check FAILED (unfixable
    HIGH/CRITICAL findings); the user then chooses to override (continue) or
    block via `security_override`."""
    return {}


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

# ── Checkpointer (enables one graph to pause at gates and resume) ─────────────
# Node names the pipeline interrupts BEFORE.  Reaching either pauses the run
# with its full state persisted in the checkpointer, so the API can resume the
# SAME graph after the user decides — no separate "tail" / "post-approval"
# graphs.
GATE_NODES = ["security_approval", "extraction_approval", "architecture_approval", "human_approval"]

_checkpointer = None  # process-wide singleton, shared across runs by thread_id


async def get_checkpointer():
    """Return the pipeline checkpointer (created once per process).

    Default is an in-process `InMemorySaver` — the same durability as the
    router's in-memory run store, with no external dependency.  Set
    `PIPELINE_CHECKPOINTER=postgres` to persist checkpoints in Postgres
    (survives restarts) via `langgraph-checkpoint-postgres`; any failure to
    connect/setup falls back to in-memory so the pipeline still runs.
    """
    global _checkpointer
    if _checkpointer is not None:
        return _checkpointer

    # The checkpointer serialises our Pydantic state types, which langgraph's
    # msgpack serde warns about (once per type) as "unregistered". They
    # deserialize correctly in the current permissive mode; quiet the
    # one-time deprecation burst rather than enumerate ~30 state classes.
    logging.getLogger("langgraph.checkpoint.serde.jsonplus").setLevel(logging.ERROR)

    # Read via settings (which loads .env) — NOT os.getenv, since .env is not
    # mirrored into os.environ, so os.getenv would always see the default.
    from backend.shared.config import settings
    _mode = (settings.PIPELINE_CHECKPOINTER
             or os.getenv("PIPELINE_CHECKPOINTER", "memory")).lower()
    if _mode == "postgres":
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import AsyncConnectionPool
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            pool = AsyncConnectionPool(
                conn_string=_pg_conn_string(),
                max_size=10, open=False,
                kwargs={"autocommit": True, "row_factory": dict_row},
            )
            await pool.open()
            saver = AsyncPostgresSaver(pool)
            await saver.setup()          # idempotent: creates checkpoint tables
            _checkpointer = saver
            logger.info("[pipeline] checkpointer: postgres")
            return _checkpointer
        except Exception as exc:
            logger.warning(
                "[pipeline] postgres checkpointer unavailable (%s); "
                "falling back to in-memory", exc,
            )

    from langgraph.checkpoint.memory import InMemorySaver
    _checkpointer = InMemorySaver()
    logger.info("[pipeline] checkpointer: in-memory")
    return _checkpointer


def _pg_conn_string() -> str:
    """psycopg-v3 DSN for the checkpointer (no SQLAlchemy `+driver` suffix)."""
    from backend.shared.config import settings
    url = settings.DATABASE_URL or os.getenv("DATABASE_URL")
    if url:
        return url.replace("postgresql+psycopg2://", "postgresql://") \
                  .replace("postgresql+psycopg://", "postgresql://")
    return (
        f"postgresql://{settings.POSTGRES_USER}:{settings.POSTGRES_PASSWORD}"
        f"@{settings.POSTGRES_HOST}:{settings.POSTGRES_PORT}/{settings.POSTGRES_DB}"
    )


def pipeline_config(run_id: str) -> dict:
    """LangGraph config that keys this run's checkpoint thread."""
    return {"configurable": {"thread_id": run_id}}


def build_pipeline(checkpointer=None):
    """Compile the full pipeline as ONE checkpointed graph.

    Pass the shared `checkpointer` (from `get_checkpointer()`) so the run can
    pause at the approval gates and be resumed later via the same thread_id.
    `checkpointer=None` (e.g. the `__main__` diagram path) compiles with a
    throwaway in-memory saver.
    """
    if checkpointer is None:
        from langgraph.checkpoint.memory import InMemorySaver
        checkpointer = InMemorySaver()

    graph = StateGraph(PipelineState)

    # ── Nodes ─────────────────────────────────────────────────────────────────
    graph.add_node("setup_sandbox",        setup_sandbox)
    # These two fan out in parallel — run each in its own thread so their
    # blocking sandbox/Azure calls actually overlap (see _threaded).
    graph.add_node("code_intelligence",    _threaded(code_intelligence))
    graph.add_node("source_security_scan", _threaded(source_security_scan))
    graph.add_node("cleanup_sandbox",      cleanup_sandbox)
    graph.add_node("security_approval",    security_approval_gate)
    graph.add_node("set_blocked",          set_blocked)
    graph.add_node("artifact_generator",   artifact_generator.run)
    graph.add_node("use_existing_artifacts", use_existing_artifacts)
    graph.add_node("iac_generator",        iac_generator.run)
    graph.add_node("iac_security_scan",    security_compliance.run)
    graph.add_node("extraction_approval", extraction_approval_gate)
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

    # ── Source security scan → ALWAYS converge at cleanup_sandbox ─────────────
    # Even when the scan blocks the run, route through cleanup_sandbox so the
    # sandbox container is always destroyed (no leaked fixture); the blocked
    # decision is then enforced AFTER teardown by `route_after_cleanup`.
    graph.add_conditional_edges(
        "source_security_scan",
        should_continue_after_source_security,
        {"continue": "cleanup_sandbox", "skip": "cleanup_sandbox", "blocked": "cleanup_sandbox"},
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
    # After teardown: if the source-security compliance check FAILED, pause at
    # the SECURITY-REVIEW gate so the user decides (override & continue, or
    # follow the recommendation and block) — instead of auto-terminating.
    # Otherwise proceed straight to the mandatory EXTRACTION-REVIEW gate.
    graph.add_conditional_edges(
        "cleanup_sandbox",
        route_after_cleanup,
        {"blocked": "security_approval", "proceed": "extraction_approval"},
    )
    # The security gate resumes into either path based on the user's decision.
    graph.add_conditional_edges(
        "security_approval",
        route_after_security,
        {"override": "extraction_approval", "block": "set_blocked"},
    )
    graph.add_edge("set_blocked", END)
    # After the gate resumes, run or skip cloud_selector. NOTE: this skip is an
    # optimization (a cloud was already pinned), NOT an approval bypass.
    graph.add_conditional_edges(
        "extraction_approval",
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
    # The ARCHITECTURE-REVIEW gate is MANDATORY — always pause after the
    # proposer so the user approves the proposed design before synthesis.
    # Unconditional edge = it cannot be skipped.
    graph.add_edge("architecture_proposer", "architecture_approval")
    # On resume the gate routes to synthesis vs. adopting existing artifacts
    # (or END on rejection).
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

    # ── iac_security_scan → blocked, retry, or FinOps ────────────────────────
    graph.add_conditional_edges(
        "iac_security_scan",
        should_continue_after_iac_security,
        {"continue": "finops", "retry": "iac_generator", "exhausted": END},
    )

    # ── FinOps (cost estimate) runs BEFORE the gate so the developer can make
    #    an informed deploy decision from the projected cost ──────────────────
    graph.add_edge("finops", "human_approval")

    # ── human_approval → approved (deploy) or rejected ───────────────────────
    graph.add_conditional_edges(
        "human_approval",
        route_after_approval,
        {"approved": "observability", "rejected": END},
    )

    # ── post-approval: observability applies the Terraform + observes ────────
    graph.add_edge("observability", END)

    # Compile with the checkpointer + interrupts so the SAME graph pauses at
    # the architecture-review and deploy-approval gates and resumes in place.
    return graph.compile(checkpointer=checkpointer, interrupt_before=GATE_NODES)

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