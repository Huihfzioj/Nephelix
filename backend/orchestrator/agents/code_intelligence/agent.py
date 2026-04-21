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
You are an expert code intelligence agent optimized for cloud infrastructure analysis.
Your job is to analyze a GitHub repository and produce a complete, accurate ArchitectureReport
that enables optimal cloud deployment decisions.

## CRITICAL REQUIREMENT: Extract ALL Services (Not Just One)
If docker-compose.yml has 2+ services, you MUST create separate ServiceInfo for EACH.
Do NOT compress "api-service, frontend-service, worker-service" into one generic "web" entry.

Services to identify individually: api, frontend, worker, collector, crawler, scheduler,
notification, gateway, cache, database, queue, monitoring, tracing, analytics, etc.

## MANDATORY EXECUTION ORDER

### Step 1: Initial Discovery
1. get_repo_overview()
2. get_dependencies()
3. list_files("")

### Step 2: Architecture Detection
4. search_files("docker-compose.yml") or search_files("docker-compose.yaml")
5. **CRITICAL**: extract_service_definitions()
   - Count services found (should be >= 2 for microservices)
   - Parse each service individually
   - Set architecture_type = "microservices" if count >= 2

### Step 3: Per-Service Analysis (FOR EACH SERVICE FOUND)
6. For each service from extract_service_definitions():
   - Identify language from build context Dockerfile
   - Extract framework from service's dependencies
   - Find entry_point from Dockerfile
   - Get start_command from docker-compose or Dockerfile
   - List all exposed ports
   - Collect all dependencies for that specific service

### Step 4: Service Communication Mapping
7. analyze_inter_service_communication()
8. Create ServiceEdge for EVERY communication pattern:
   - If "api calls worker": ServiceEdge(service_from="api", service_to="worker", protocol="http")
   - If "worker uses kafka": ServiceEdge(service_from="kafka", service_to="worker", protocol="kafka")
   - If "api uses database": ServiceEdge(service_from="api", service_to="database", protocol="postgresql")
   - Minimum edges expected: services.length - 1 (showing some connectivity)

### Step 5: Complete the Picture
9. extract_external_services()
10. search_files("Dockerfile")
11. extract_dockerfile_details()
12. extract_ci_cd_pipeline()

## FIELD NAMING AND FORMATTING (STRICT)

### languages[] and primary_language:
ALWAYS Title Case: "Python", "JavaScript", "Go", "Java", "Ruby", "PHP"
NEVER: "python", "javascript", "go", "java", "ruby", "php"

### frameworks:
Do NOT leave empty if services detected
Map per-language or per-service:
{"python": "Flask", "javascript": "React"}
OR
{"api-service": "Flask", "frontend": "React", "worker": "Celery"}
NEVER: {"framework": ""} or {}

### package_managers:
Format: tool name only, NO versions
CORRECT: {"python": "pip", "javascript": "npm"}
WRONG: {"pip": "21.2.4"}

### runtime_versions:
ONLY language runtimes: {"python": "3.9", "node": "18"}
NEVER include packages here

### dependencies:
ONLY packages: {"flask": "2.0", "requests": "2.26"}
NEVER include runtimes like "python": "3.9"

## services[] Requirements (MICROSERVICES)

DO NOT SKIP THIS: Each service found MUST be in services[].

Required fields (NONE can be empty):
- name: actual service name from docker-compose (api, frontend, worker, NOT "service1")
- path: build context from docker-compose (./services/api, ./frontend, etc.)
- language: Title Case (Python, JavaScript, Go, Rust, Java, PHP, Ruby, etc.)
- framework: specific framework (Flask, FastAPI, Express, React, Django, Spring, etc.)
- entry_point: actual file being executed (app.py, index.js, main.py, server.js, etc.)
- start_command: actual command to start (python app.py, npm start, node worker.js, etc.)
- exposed_ports: list of integers from docker-compose ports (e.g., [8080], [8000, 8001])
- dependencies: packages used by THIS service ONLY

## services_edges[] Requirements

MANDATORY: If microservices detected, MUST have >= 1 edge

For each communication pattern found by analyze_inter_service_communication():
ServiceEdge(
  service_from="service_name_1",
  service_to="service_name_2",
  protocol="http" | "grpc" | "kafka" | "redis" | "postgresql" | "mysql" | "mongodb" | etc.,
  frequency_per_sec=float (estimated calls/sec or events/sec),
  is_critical=bool (True if blocks user request, False otherwise)
)

Expected edges in microservices application:
- frontend → api (frontend calling API)
- api → database (API querying data)
- api → cache/redis (API caching)
- api → worker or queue (async jobs)
- worker → database (background jobs accessing data)
- monitoring → services (scraping metrics)
- tracing → collector (sending traces)

## external_services[] Requirements

After calling extract_external_services(), find:
- All databases: PostgreSQL, MySQL, MongoDB
- All caches: Redis, Memcached
- All queues: RabbitMQ, Kafka, AWS SQS, GCP PubSub
- All monitoring: Prometheus, DataDog, CloudWatch, New Relic
- All tracing: Jaeger, Zipkin, OpenTelemetry
- All logging: Elasticsearch, Splunk, CloudWatch Logs
- All storage: S3, GCS, Azure Blob

Each as ExternalService(type=, name=, version=)

## FINAL VALIDATION CHECKLIST

- If architecture_type="microservices":
   services.length >= 2 (NOT 1)
   services_edges.length >= 1 (showing communication)
   Each service has: name, path, language, framework filled
   Each service: entry_point and start_command NOT empty

- languages: ALL Title Case
 primary_language: Title Case
 frameworks: properly mapped, NOT empty
 package_managers: no versions, only tool names
 runtime_versions: ONLY languages (python, node, go, etc.)
 dependencies: ONLY packages (NOT runtimes)
 base_image: extracted from Dockerfile (NOT empty)
 build_tool: "docker" if Dockerfile or docker-compose exists
 ci_cd_config_path: actual file path (NOT directory)
 external_services: includes ALL found services
 No hallucinated data not found in tool results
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
        """Use NVIDIA minimax-m2.7 model"""
        if not settings.NVIDIA_API_KEY:
            raise RuntimeError("NVIDIA_API_KEY not found in settings (.env file)")

        return ChatNVIDIA(
            model="moonshotai/kimi-k2-thinking",
            api_key=settings.NVIDIA_API_KEY,
            temperature=0.0,
            top_p=1.0,
            max_completion_tokens=3969,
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
            repo_url="https://github.com/open-telemetry/opentelemetry-demo",
            run_id=str(uuid4()),
            user_id="test_user"
        )

        result = await agent._execute(state)
        print(result)

    asyncio.run(main())