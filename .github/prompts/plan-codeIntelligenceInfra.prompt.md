## Plan: Code-Intelligence Tooling for Tailored Terraform

Build a tool-calling “code intelligence → infra prompt” agent inside the existing LangGraph orchestrator. The agent runs cheap/static analysis on the host, runs dynamic/high-risk execution in an Azure sandbox (containerized), then consolidates all tool outputs into a structured InfraSpec + a highly detailed prompt that the Terraform-generation LLM uses. Add a validation/correction loop (terraform validate/plan + security tools) to ensure the output actually works.

**Steps**
1. Inventory and normalize inputs (blocking for everything else)
   - Define a single canonical input object: repo URL/ref, desired environments (dev/stage/prod), policy profile, target clouds (multi-cloud), and sandbox credentials/limits.
   - Decide the “artifact contract” for every tool: JSON schema + where it is stored per run_id (use existing workspace pattern).

2. Add a ToolRunner abstraction for async host + Azure execution
   - Create a small interface: run(command/tool, inputs) -> (artifact refs, stdout/stderr, exit status, timing).
   - Implement two backends:
     - HostRunner: local subprocess/httpx calls for low-risk tools.
     - AzureRunner: submits a job to Azure sandbox (ACI/Container Apps/AKS Job), streams logs, uploads artifacts to Blob, returns artifact URLs.
   - Support true concurrency: within a single agent use asyncio.gather to launch HostRunner tasks + AzureRunner jobs simultaneously.

3. Upgrade GitHub integration into a first-class intelligence tool (host)
   - Add a GitHub REST/GraphQL client wrapper (httpx async) with:
     - repo metadata, languages, default branch
     - workflow detection (.github/workflows), CI/CD signals
     - directory tree & targeted file fetch (manifest discovery)
     - pagination + rate-limit handling (X-RateLimit-* headers)
   - Keep existing “clone via container” adapter, but make API scanning the fast-first path.

4. Implement real CodeIntelligenceAgent (host-first, sandbox-optional)
   - Replace mock ArchitectureReport with a deterministic pipeline:
     - Repo manifest parsing: pyproject/requirements, package.json/pnpm-lock/yarn.lock, Dockerfile, compose, k8s/helm, Makefile.
     - Entry point + port inference: Dockerfile EXPOSE/CMD, framework defaults, known conventions.
     - Dependency-to-service mapping: detect DB/cache/queue/object storage requirements from libs and config.
     - CI/CD inference: GitHub Actions, docker build steps, test commands.
   - Produce two structured outputs:
     - ArchitectureReport (existing field)
     - InfraSpec (new): resources, networking, secrets, observability, deployment strategy, scaling, state backend.

5. Add dynamic “runtime probe” jobs in Azure sandbox (high-risk)
   - Run jobs in parallel with static analysis when possible:
     - Build containers (or run existing Dockerfiles) and execute smoke tests
     - Execute unit/integration tests to confirm commands and env vars
     - Optional: run service locally to confirm listen ports/health endpoints
   - Emit RuntimeProbeReport artifacts that can override/confirm static guesses.

6. Build a PromptBundle generator (the thing you benchmarked for quality)
   - Convert (ArchitectureReport + InfraSpec + RuntimeProbeReport + CloudSelection + RAG context) into a long, highly structured prompt:
     - Explicit module/resource requirements
     - Environment separation strategy
     - Terraform state backend choice per cloud
     - Naming conventions, tagging/labels, outputs required
     - Security posture (least privilege, private networking, secrets)
     - Operational requirements (logging/metrics/tracing)
     - “Must pass” validations (fmt, validate, plan, checkov/tfsec/tflint)
   - Keep the prompt as a persisted artifact so generation is reproducible.

7. Wire into IaC generator + validation/correction loops
   - Update iac_generator to actually call the chosen LLM with PromptBundle + RAG section.
   - Run validation in the sandbox (terraform init/validate/plan) and feed errors back for self-correction.
   - Run IaC security scanning (Checkov/tfsec/tflint/OPA) in parallel where feasible.

8. Fix current blockers in validation/security agents so the toolchain can run
   - Resolve Python syntax issues in the validators and security_compliance agent (several f-string quote bugs) and add a minimal unit test that imports these modules.

9. Add observability + traceability for the agent itself
   - Persist: tool inventory, versions, timings, and all artifacts per run_id.
   - Redact secrets from logs; store credentials only in the sandbox.

**Relevant files**
- backend/orchestrator/agents/code_intelligence/agent.py — currently returns mock ArchitectureReport; replace with real tool-based extraction.
- backend/orchestrator/agents/iac_generator/agent.py — currently has stubbed LLM call; make it consume PromptBundle + RAG.
- backend/orchestrator/agents/iac_generator/validators.py — terraform fmt/init/validate/plan pipeline; run inside sandbox; fix syntax issues.
- backend/orchestrator/agents/security_compliance/agent.py — Checkov/Trivy/OPA orchestration; fix syntax issues; parallelize tool execution.
- backend/orchestrator/pipeline/graph.py and backend/orchestrator/pipeline/conditions.py — add/adjust nodes or keep concurrency inside agents.
- backend/shared/schemas/pipeline_state.py — add fields for InfraSpec, PromptBundle, RuntimeProbeReport, tool artifacts.
- backend/shared/workspace.py — artifact storage conventions per run_id.
- backend/vcs_adapter/github.py — currently clones via container; add GitHub API client (or a sibling module) and rate-limit aware scanning.
- scripts/build_rag.py and vector_db/ — RAG corpus for Terraform docs/modules.

**Verification**
1. Unit: import tests for validators/security agents (ensures no syntax errors) + parse tests for common manifests.
2. Integration (host): run CodeIntelligenceAgent on a known repo and assert ArchitectureReport/InfraSpec populated and stable.
3. Integration (sandbox): run terraform fmt/validate/plan on generated output for each cloud choice; confirm artifacts saved.
4. Regression: run the full LangGraph pipeline once end-to-end and confirm retry loops converge when plan/validate fails.

**Decisions**
- Choose an agent that calls tools (not just an LLM consuming tool outputs) so it can: (a) gather missing facts, (b) parallelize discovery, (c) validate/correct outputs, and (d) keep side effects constrained to the sandbox.
- Host executes read-only/static tooling; Azure sandbox executes dynamic/high-risk tooling (build/run/apply), in parallel.
- Keep multi-cloud selection via existing cloud_selector output; the PromptBundle is cloud-parameterized.

**Further Considerations**
1. Azure sandbox substrate: ACI vs Container Apps Jobs vs AKS Jobs; pick the one with best log streaming + artifact egress (Blob) for your org.
2. State backend: decide the default per cloud (S3+Dynamo, Azure Storage, GCS) and encode it as a required output in the prompt.
3. Prompt vs intermediate spec: keep both; InfraSpec is structured and diffable, PromptBundle is optimized for Terraform generation model quality.
