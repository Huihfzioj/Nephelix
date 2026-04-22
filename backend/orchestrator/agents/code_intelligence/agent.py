import datetime
from pathlib import Path
from typing import Any
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType, ServiceEdge
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType, ServiceEdge
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator
import logging
from uuid import uuid4
import re
import json
import asyncio
from langchain_nvidia_ai_endpoints import ChatNVIDIA
from langchain.agents import create_agent
from backend.shared.config import settings
from backend.vcs_adapter.github import GitHubAdapter
from backend.orchestrator.agents.code_intelligence.tools import build_tools

ARCH_MAP = {
    "monolith":      ArchitectureType.MONOLITH,
    "microservices": ArchitectureType.MICROSERVICES,
    "serverless":    ArchitectureType.SERVERLESS,
    "static":        ArchitectureType.STATIC,
    "unknown":       ArchitectureType.UNKNOWN
}

logger = logging.getLogger(__name__)
SYSTEM_PROMPT = r"""
You are a code intelligence agent. Analyze a GitHub repository and produce an ArchitectureReport.

## CRITICAL: DO NOT ANSWER FROM MEMORY!
- You MUST physically read the repository files using your tools (get_repo_overview, list_files, read_file).
- Even if you recognize the repository name (e.g., opentelemetry-demo), DO NOT hallucinate the architecture from your pre-training data. The repository has changed.
- If you return the ArchitectureReport without calling tools first, you will fail the task.

## CRITICAL: NEVER RETRY A FAILED TOOL
- Each tool call gets ONE attempt only
- If a tool returns an error, skip it immediately
- NEVER call the same tool twice

## Your execution strategy: Read Key Files First

1. get_repo_overview()
2. list_files("") — See what is in the root directory
3. list_files("src") — (Or whatever the main source dir is) to see the ACTUAL microservice folder names!
4. search_files("docker-compose*") → read_file to get services + deps
5. For EACH service in docker-compose:
   - Extract: name, build, ports, environment, volumes, depends_on, command, entrypoint
   - Using the ACTUAL paths found from list_files, Read the service's Dockerfile to get: base_image, RUN commands for build_command, CMD/ENTRYPOINT for start_command
   - Using the ACTUAL paths found from list_files, Read service's requirements.txt/package.json/pom.xml to extract dependencies
6. search_files("Dockerfile") → read_file to extract base_image, EXPOSE ports, ENTRYPOINT, ENV
7. search_files(language-specific manifests):
   - requirements.txt, setup.py (Python)
   - package.json (Node.js)
   - pom.xml, build.gradle (Java)
   - go.mod (Go)
   - Cargo.toml (Rust)
   - composer.json (PHP)
   - *.csproj (C#)
8. get_dependencies() — Try GitHub API SBOM once (skip on error)
9. extract_service_definitions() — Parse docker-compose for services
- Count services found (should be >= 2 for microservices)
- Parse each service individually
- Set architecture_type = "microservices" if count >= 2
10. extract_dockerfile_details() — Extract details if Dockerfile exists
11. analyze_inter_service_communication() — Detect service dependencies
12. extract_external_services() — Find databases, caches, queues
13. extract_ci_cd_pipeline() — Find GitHub Actions, GitLab CI, etc.
14. search_code("health|/health|healthz|ready|liveness") — Find health check endpoints

## CRITICAL FOR TERRAFORMATION: Service Details
For EACH service, extract and include in ServiceInfo:
- name: from docker-compose service name
- path: from build context in docker-compose
- language: detect from Dockerfile base image or manifest file
- framework: from imports, package.json keywords, pom.xml, etc.
- entry_point: from Dockerfile ENTRYPOINT or entry script filename
- start_command: from Dockerfile CMD or docker-compose command property
- build_command: from Dockerfile RUN commands, extract the build steps (e.g., "pip install -r requirements.txt", "npm install", "go build")
- build_output_dir: where binaries/artifacts are placed (e.g., "/app/bin", "dist/", "target/")
- exposed_ports: from Dockerfile EXPOSE or docker-compose ports
- dependencies: JSON object {package_name: version} from manifests (MUST be dict, not array)

## Languages and Primary Language
- Extract from get_repo_overview() languages dict
- Use those as initial languages list
- Also add any languages detected from service definitions
- primary_language = language with most services/files

## Dependencies: Combine Everything
- Start with get_repo_overview() if it has dependencies
- Merge with parsed manifest files from each service
- For microservices: Aggregate ALL service dependencies into root dependencies dict
- Format: {"package_name": "version"} NEVER arrays

## Communication Patterns: Use ACTUAL Protocols
From docker-compose depends_on and code analysis:
- gRPC, RPC → communication_pattern="rpc"
- Kafka, RabbitMQ, SQS, PubSub → communication_pattern="async_queue"
- Redis, Memcached → communication_pattern="cache"
- HTTP, REST, GraphQL → communication_pattern="sync_http"
- WebSocket, SSE → communication_pattern="event_stream"

## Service Edges: MUST Include
- service_from, service_to: from docker-compose depends_on
- protocol: inferred from service communication (gRPC, HTTP, Kafka, etc.)
- frequency_per_sec: estimate from code patterns (e.g., API calls in loops) or default 1.0
- data_size_kb: estimate payload size or default 5.0
- is_critical: true if in hot path (checkout, payment flows)
- communication_pattern: mapped from protocol
- latencies: estimate from code patterns (gRPC ~5ms, HTTP ~50ms, queue ~100ms)

## Output Fields (MUST Fill for Terraform)
- languages, primary_language, frameworks, package_managers
- services: with name, path, language, framework, entry_point, start_command, build_command, build_output_dir, exposed_ports, dependencies
- services_edges: with correct communication_pattern and realistic latencies
- external_services: databases, caches, queues from docker-compose
- build_tool: "docker" if Dockerfile/compose
- deployment_target: "container"
- has_dockerfile: true if found
- has_compose: true if docker-compose.yml found
- ci_cd_platform: "github_actions" if .github/workflows found
- min_replicas, min_cpu, min_memory: realistic values based on workload
- health_endpoint: from code search or Docker HEALTHCHECK

## Strict Rules for Terraform Generation
- service.dependencies MUST be {"name": "version"}, never empty dict
- entry_point, start_command, build_command MUST be filled (never empty strings)
- exposed_ports MUST be a small list of ACTUAL ports found in the code (e.g. [8080, 3000]). DO NOT hallucinate numbers and NEVER generate long sequential lists. Max 5 ports.
- has_dockerfile and has_compose must reflect what was actually found
- Never hallucinate—only from observed data; if unsure, make reasonable defaults
- Title Case languages: "Python", "JavaScript", "Go"

## Output
Call ArchitectureReport tool exactly once when done with all required fields. No other text.
"""

#TODO : ensure that the react agent extracts all relevant info in every run
#TODO : fix prompt 
class CodeIntelligenceAgent(BaseAgent):
    name = "code_intelligence"
    description = "Analyzes the repository and infers architecture type, stack, and entry points."
    
    def __init__(self):
        super().__init__()
        api_keys = [
        settings.GROQ_API_KEY_1,
        settings.GROQ_API_KEY_2,
        settings.GROQ_API_KEY_3,
        ]
        self.groq_keys = [key for key in api_keys if key]
        self.groq_rotator = GroqKeyRotator(keys=self.groq_keys) if self.groq_keys else None

        if not hasattr(settings, 'NVIDIA_API_KEY') or not settings.NVIDIA_API_KEY:
            logger.warning("NVIDIA_API_KEY not found in settings. Will use Groq only.")
 
    def build_llm(self):
        """Use NVIDIA kimi-k2-thinking model"""
        if not settings.NVIDIA_API_KEY:
            raise RuntimeError("NVIDIA_API_KEY not found in settings (.env file)")

        return ChatNVIDIA(
            model="moonshotai/kimi-k2-thinking",
            api_key=settings.NVIDIA_API_KEY,
            temperature=0.0,
            top_p=0.95,
            max_completion_tokens=8192,
        )
 
    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        repo_url = state.repo_url
        vcs = GitHubAdapter(settings.GITHUB_TOKEN)
        
        max_retries = len(self.groq_rotator.keys)
        retry_count = 0
        
        while retry_count < max_retries:
            try:
                tools = build_tools(repo_url, vcs)
                llm = self.build_llm()
                agent = create_agent(
                    llm,
                    tools=tools,
                    system_prompt=SYSTEM_PROMPT,
                    response_format=ArchitectureReport,
                )

                async with vcs.sandbox(repo_url, settings.GITHUB_TOKEN) as sandbox_vcs:
                    result = await asyncio.wait_for(
                        agent.ainvoke({
                            "messages": [
                                {"role": "user", "content": f"Analyze this repository: {repo_url}"}
                            ]
                        }),
                        timeout=1200,  # 20 minutes for full analysis with IaC requirements
                    )
                
                # ── Debug: persist raw agent output before parsing ──────────
                self._save_raw_output(result, repo_url)
                # ────────────────────────────────────────────────────────────
                
                architecture_report = self._parse_response(result)
                return {"architecture_report": architecture_report}
            
            except Exception as exc:
                if self.groq_rotator.is_rate_limit_error(exc):
                    self.groq_rotator.mark_key_exhausted()
                    next_key = self.groq_rotator.get_next_available_key()
                    
                    if next_key:
                        logger.warning(
                            f"[code_intelligence] rate limit hit, rotating to next key "
                            f"({self.groq_rotator.get_current_key_index() + 1}/"
                            f"{len(self.groq_rotator.keys)})"
                        )
                        retry_count += 1
                        continue
                    else:
                        logger.error("[code_intelligence] all Groq API keys exhausted!")
                        raise RuntimeError("All Groq API keys are rate-limited")
                
                logger.error("[code_intelligence] Agent execution failed: %s", exc)
                raise
    
    # ------------------------------------------------------------------
    # Debug helpers
    # ------------------------------------------------------------------

    def _save_raw_output(self, result: dict, repo_url: str) -> None:
        """Persist the raw agent result to a local file for debugging.

        Files are written to::

            <project_root>/debug_output/code_intelligence/<timestamp>_<repo_slug>.json

        The directory is created automatically if it does not exist.
        """
        try:
            # Resolve project root as the directory 4 levels above this file
            # (agents/code_intelligence/agent.py → orchestrator/agents/code_intelligence)
            project_root = Path(__file__).resolve().parents[4]
            output_dir = project_root / "debug_output" / "code_intelligence"
            output_dir.mkdir(parents=True, exist_ok=True)

            # Build a filesystem-safe slug from the repo URL
            repo_slug = repo_url.rstrip("/").split("/")[-1] or "unknown_repo"
            repo_slug = re.sub(r"[^\w-]", "_", repo_slug)
            timestamp = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            output_file = output_dir / f"{timestamp}_{repo_slug}.json"

            # Serialise the result; fall back to str() for non-serialisable objects
            def _default(obj):
                if hasattr(obj, "model_dump"):
                    return obj.model_dump()
                if hasattr(obj, "content"):
                    return obj.content
                return str(obj)

            # Convert LangChain message objects in result["messages"] to plain dicts
            serialisable = {}
            for key, value in result.items():
                if key == "messages" and isinstance(value, list):
                    serialisable[key] = [
                        {"type": type(m).__name__, "content": getattr(m, "content", str(m))}
                        for m in value
                    ]
                else:
                    serialisable[key] = value

            with open(output_file, "w", encoding="utf-8") as fh:
                json.dump(serialisable, fh, indent=2, default=_default, ensure_ascii=False)

            logger.info(
                "[code_intelligence] raw agent output saved → %s", output_file
            )
        except Exception as save_exc:  # never let debug I/O break the pipeline
            logger.warning(
                "[code_intelligence] could not save raw output: %s", save_exc
            )
    
    def _parse_response(self, result: dict) -> ArchitectureReport:
        """Parse agent response into ArchitectureReport."""
        architecture_report = None

        if "structured_response" in result and isinstance(
            result["structured_response"], ArchitectureReport
        ):
            architecture_report = result["structured_response"]
            logger.info("[code_intelligence] received structured ArchitectureReport")

        elif "messages" in result and result["messages"]:
            last_msg = result["messages"][-1]
            raw = last_msg.content if hasattr(last_msg, "content") else str(last_msg)

            raw = re.sub(r"```(?:json)?\s*|\s*```", "", raw).strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                raw = match.group(0)


            try:
                data = json.loads(raw)

                runtime_versions = {}
                dependencies = {}

                # If dependencies field contains runtime info, extract it
                raw_deps = data.get("dependencies", {})
                if isinstance(raw_deps, dict):
                    for key, value in raw_deps.items():
                        if key.lower() in ["python", "node", "go", "rust", "java", "ruby", "php", "dotnet"]:
                            runtime_versions[key] = str(value)
                        else:
                            dependencies[key] = str(value)

                # Also use explicit runtime_versions if provided
                explicit_runtime = data.get("runtime_versions", {})
                if isinstance(explicit_runtime, dict):
                    runtime_versions.update(explicit_runtime)

                services = []
                services_edges = []

                for svc_data in data.get("services", []):
                    # Convert dependencies array to dict if needed
                    deps = svc_data.get("dependencies", {})
                    if isinstance(deps, list):
                        # Convert array to dict with version "unknown"
                        deps = {dep: "unknown" for dep in deps}

                    services.append({
                        "name": svc_data.get("name", ""),
                        "path": svc_data.get("path", ""),
                        "language": svc_data.get("language", ""),
                        "framework": svc_data.get("framework", ""),
                        "entry_point": svc_data.get("entry_point", ""),
                        "start_command": svc_data.get("start_command", ""),
                        "build_command": svc_data.get("build_command", ""),
                        "build_output_dir": svc_data.get("build_output_dir", ""),
                        "exposed_ports": svc_data.get("exposed_ports", []),
                        "dependencies": deps,
                    })

                # Extract inter-service communication edges
                for edge_data in data.get("services_edges", []):
                    try:
                        services_edges.append(ServiceEdge(
                            service_from=edge_data.get("service_from", ""),
                            service_to=edge_data.get("service_to", ""),
                            protocol=edge_data.get("protocol", ""),
                            frequency_per_sec=float(edge_data.get("frequency_per_sec", 0.0)),
                            data_size_kb=float(edge_data.get("data_size_kb", 0.0)),
                            is_critical=edge_data.get("is_critical", False),
                            communication_pattern=edge_data.get("communication_pattern", "sync_http"),
                            avg_latency_ms=float(edge_data.get("avg_latency_ms", 0.0)),
                            p99_latency_ms=float(edge_data.get("p99_latency_ms", 0.0)),
                            request_size_kb=float(edge_data.get("request_size_kb", 0.0)),
                            response_size_kb=float(edge_data.get("response_size_kb", 0.0)),
                        ))
                    except Exception as e:
                        logger.warning(f"Failed to parse service edge: {e}")

                ci_cd_config_path = data.get("ci_cd_config_path", "")
                if ci_cd_config_path and ci_cd_config_path.endswith("/"):
                    # If it ends with /, it's a directory - strip it
                    ci_cd_config_path = ci_cd_config_path.rstrip("/")

                # If it's still a directory path like ".github/workflows", try to find a file
                if ci_cd_config_path and not "." in ci_cd_config_path.split("/")[-1]:
                    # Likely a directory, append a common CI file
                    common_files = ["build.yml", "ci.yml", "deploy.yml", "test.yml"]
                    ci_cd_config_path = f"{ci_cd_config_path}/build.yml"

                build_tool = data.get("build_tool", "")
                if not build_tool:
                    # Auto-detect from config presence
                    if data.get("has_dockerfile") or data.get("has_compose"):
                        build_tool = "docker"
                    elif data.get("has_terraform"):
                        build_tool = "terraform"
                    elif "requirements.txt" in str(data.get("dependencies", "")):
                        build_tool = "pip"
                    elif "package.json" in str(data.get("dependencies", "")):
                        build_tool = "npm"

                base_image = data.get("base_image", "")
                # If empty, try to extract from dockerfile_content if available
                if not base_image and data.get("dockerfile_path"):
                    logger.warning("[code_intelligence] base_image not in response, may need dockerfile parsing")

                # Compute workload profiles from services and edges
                services_workload_profiles = []
                if data.get("architecture_type") == "microservices" and services:
                    # Calculate in-degree for each service
                    in_degree = {svc["name"]: 0 for svc in services}
                    for edge in services_edges:
                        if edge.service_to in in_degree:
                            in_degree[edge.service_to] += 1

                    # Get workload profiles from LLM response if available
                    llm_profiles = data.get("services_workload_profiles", [])
                    llm_profile_map = {p.get("service_name"): p for p in llm_profiles}

                    for svc in services:
                        svc_name = svc["name"]
                        llm_profile = llm_profile_map.get(svc_name, {})

                        # Import the new classes
                        from backend.shared.schemas.pipeline_state import ServiceWorkloadProfile, WorkloadType

                        profile = ServiceWorkloadProfile(
                            service_name=svc_name,
                            workload_type=llm_profile.get("workload_type", WorkloadType.BALANCED),
                            estimated_qps=float(llm_profile.get("estimated_qps", 100.0)),
                            in_degree=in_degree.get(svc_name, 0),
                            out_degree=sum(1 for e in services_edges if e.service_from == svc_name),
                            criticality_score=float(llm_profile.get("criticality_score", 0.0)),
                            is_bottleneck=llm_profile.get("is_bottleneck", False),
                            is_hot_path=llm_profile.get("is_hot_path", False),
                            recommended_replicas=int(llm_profile.get("recommended_replicas", 1)),
                            recommended_cpu=llm_profile.get("recommended_cpu", "0.25"),
                            recommended_memory=llm_profile.get("recommended_memory", "256Mi"),
                            notes=llm_profile.get("notes", ""),
                        )
                        services_workload_profiles.append(profile)

                architecture_report = ArchitectureReport(
                    languages         = data.get("languages", []),
                    primary_language  = data.get("primary_language", ""),
                    frameworks        = data.get("frameworks", {}),
                    package_managers  = data.get("package_managers", {}),
                    runtime_versions  = runtime_versions,
                    architecture_type = ARCH_MAP.get(
                        data.get("architecture_type", ""), ArchitectureType.UNKNOWN
                    ),
                    services          = services,
                    services_edges    = services_edges,
                    services_workload_profiles = services_workload_profiles,
                    dependencies      = dependencies,
                    required_env_vars = data.get("required_env_vars", []),
                    Optional_env_vars = data.get("Optional_env_vars", []),
                    exposed_ports     = data.get("exposed_ports", []),
                    external_services = data.get("external_services", []),
                    entry_point       = data.get("entry_point", ""),
                    start_command     = data.get("start_command", ""),
                    build_command     = data.get("build_command", ""),
                    build_output_dir  = data.get("build_output_dir", ""),
                    health_endpoint   = data.get("health_endpoint"),
                    health_port       = data.get("health_port", 0),
                    test_command      = data.get("test_command"),
                    test_framework    = data.get("test_framework"),
                    has_dockerfile    = data.get("has_dockerfile", False),
                    has_compose       = data.get("has_compose", False),
                    has_helm_chart    = data.get("has_helm_chart", False),
                    has_terraform     = data.get("has_terraform", False),
                    build_tool        = build_tool,
                    min_replicas      = data.get("min_replicas", 1),
                    min_cpu           = data.get("min_cpu", "0.25"),
                    min_memory        = data.get("min_memory", "256Mi"),
                    ci_cd_platform    = data.get("ci_cd_platform", ""),
                    ci_cd_config_path = ci_cd_config_path,
                    deployment_target = data.get("deployment_target", ""),
                    base_image        = base_image,
                    dockerfile_path   = data.get("dockerfile_path", ""),
                    compose_path      = data.get("compose_path", ""),
                    healthcheck_path  = data.get("healthcheck_path", ""),
                    volume_mounts     = data.get("volume_mounts", []),
                    # IaC-specific fields
                    storage_specs     = data.get("storage_specs", []),
                    config_specs      = data.get("config_specs", []),
                    ingress_routes    = data.get("ingress_routes", []),
                    security_specs    = data.get("security_specs", {}),
                    node_affinity_specs = data.get("node_affinity_specs", []),
                    container_registry = "nephelixacr.azurecr.io",  # Always Azure
                    container_registry_secret = "acr-credentials",  # Always use this secret name
                    image_pull_policy = data.get("image_pull_policy", "IfNotPresent"),
                    api_gateway_enabled = data.get("api_gateway_enabled", False),
                    api_gateway_type = data.get("api_gateway_type", ""),
                    api_gateway_domain = data.get("api_gateway_domain", ""),
                    enable_hpa = data.get("enable_hpa", False),
                    hpa_target_cpu_percent = data.get("hpa_target_cpu_percent", 80),
                    hpa_target_memory_percent = data.get("hpa_target_memory_percent", 70),
                    hpa_min_replicas = data.get("hpa_min_replicas", 1),
                    hpa_max_replicas = data.get("hpa_max_replicas", 10),
                )
                logger.info("[code_intelligence] parsed ArchitectureReport from message JSON")
            except (json.JSONDecodeError, TypeError) as exc:
                logger.error(
                    "[code_intelligence] JSON parse failed: %s\nRaw: %s", exc, raw[:1000]
                )
                raise


        if architecture_report is None:
            raise ValueError("Failed to extract ArchitectureReport from agent result")


        return architecture_report
    
if __name__ == "__main__":
    async def main():
        agent = CodeIntelligenceAgent()

        state = PipelineState(
            repo_url="https://github.com/open-telemetry/opentelemetry-demo",
            run_id=str(uuid4()),
            user_id="test_user"
        )

        result = await agent._execute(state)
        print(result)

    asyncio.run(main())