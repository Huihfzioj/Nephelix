import datetime
from pathlib import Path
from typing import Any
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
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
import yaml

ARCH_MAP = {
    "monolith":      ArchitectureType.MONOLITH,
    "microservices": ArchitectureType.MICROSERVICES,
    "serverless":    ArchitectureType.SERVERLESS,
    "static":        ArchitectureType.STATIC,
    "unknown":       ArchitectureType.UNKNOWN
}

logger = logging.getLogger(__name__)
DETERMINISTIC_PREFETCH_TOOLS = {
    "get_dependencies",
    "analyze_concurrency_patterns",
    "analyze_database_patterns",
    "analyze_io_patterns",
    "analyze_state_management",
    "analyze_memory_cpu_characteristics",
    "analyze_storage_requirements",
}
SYSTEM_PROMPT = r"""
You are a code intelligence agent.

## STEP 0 — REQUIRED BEFORE ANYTHING ELSE
Repository metadata (languages, default branch, description) is pre-fetched and provided
in the user message as trusted context.
Your very first action MUST be to call at least one repository discovery tool:
    - list_files(), search_files(), read_file(), or search_code()
If you have not called at least one discovery tool, you have not started the task yet.

## You are analyzing a repository you have NEVER seen before.
Even if the repository name appears familiar, the files have changed.
All data must come from tool results, not from memory.

## TOOL BUDGET
- Use the fewest tool calls needed to ground the report.
- Prefer compose files, manifests, and entrypoint files over broad tree walks.
- Do not enumerate the entire repository unless the root layout is unclear.
- Stop calling tools once you can fill the report with grounded data.

## CRITICAL: NEVER RETRY A FAILED TOOL
- Each tool call gets ONE attempt only
- If a tool returns an error, skip it immediately
- NEVER call the same tool twice

## Your execution strategy
1. Use `search_files("docker-compose*")` or `list_files("")` to locate the topology file.
2. Use `extract_service_definitions()` and `extract_external_services()` early.
3. Read only the most relevant Dockerfiles and manifests for services you actually found.
4. Use `analyze_inter_service_communication()` only after you know the service list.
5. Use `search_code("health|/health|healthz|ready|liveness")` only if it adds concrete value.
6. Deterministic analysis results may be precomputed in the user message; prefer using them before calling the corresponding analysis tools again.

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
- Start with the pre-fetched languages provided in the user message
- Also add any languages detected from service definitions
- primary_language = language with most services/files

## Dependencies: Combine Everything
- Start with pre-fetched metadata in the user message if relevant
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
- architecture_type: set to "microservices" when there are 2 or more services
- ci_cd_platform: "github_actions" if .github/workflows found
- min_replicas, min_cpu, min_memory: realistic values based on workload
- health_endpoint: from code search or Docker HEALTHCHECK

## Strict Rules for Terraform Generation
- service.dependencies MUST be {"name": "version"}, never empty dict
- entry_point, start_command, build_command MUST be filled (never empty strings)
- exposed_ports MUST be a small list of ACTUAL ports found in the code (e.g. [8080, 3000]). DO NOT hallucinate numbers and NEVER generate long sequential lists. Max 5 ports.
- If docker-compose has depends_on entries, services_edges MUST NOT be empty.
- If compose includes postgres/mysql/mongo/redis/valkey/kafka/rabbitmq/prometheus/grafana/jaeger/opensearch, external_services MUST include them.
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
        """Use a fast, tool-capable model for repository intelligence tasks."""
        if not settings.NVIDIA_API_KEY:
            raise RuntimeError("NVIDIA_API_KEY not found in settings (.env file)")

        return ChatNVIDIA(
            model="nvidia/llama-3.1-nemotron-ultra-253b-v1",
            api_key=settings.NVIDIA_API_KEY,
            temperature=0.1,
            top_p=1,
            max_completion_tokens=8192,
        )

    async def _prefetch_deterministic_inputs(self, tools: list[Any]) -> dict[str, str]:
        """Run deterministic analysis tools once and pass results as trusted context."""
        tools_by_name = {getattr(t, "name", ""): t for t in tools}
        prefetched: dict[str, str] = {}

        for tool_name in DETERMINISTIC_PREFETCH_TOOLS:
            tool_obj = tools_by_name.get(tool_name)
            if not tool_obj:
                continue

            try:
                raw_result = await asyncio.wait_for(tool_obj.ainvoke({}), timeout=45)
                if isinstance(raw_result, (dict, list)):
                    text_result = json.dumps(raw_result, ensure_ascii=False)
                else:
                    text_result = str(raw_result)

                if len(text_result) > 4000:
                    text_result = text_result[:4000] + "\n... [truncated]"
                prefetched[tool_name] = text_result
            except Exception as exc:
                prefetched[tool_name] = f"unavailable: {type(exc).__name__}"

        return prefetched
 
    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        repo_url = state.repo_url
        vcs = GitHubAdapter(settings.GITHUB_TOKEN)

        def _fallback_repo_meta() -> dict[str, Any]:
            repo_slug = repo_url.rstrip("/").split("/")[-1] or "unknown_repo"
            return {
                "name": repo_slug,
                "description": "",
                "default_branch": "",
                "languages": {},
                "primary_language": "",
                "topics": [],
            }

        prefetched_meta = _fallback_repo_meta()
        try:
            repo_meta = await vcs.get_repo_meta(repo_url)
            languages = repo_meta.languages or {}
            primary_language = ""
            if isinstance(languages, dict) and languages:
                try:
                    primary_language = max(languages, key=lambda k: languages[k])
                except Exception:
                    primary_language = next(iter(languages.keys()), "")
            prefetched_meta = {
                "name": repo_meta.name or "",
                "description": repo_meta.description or "",
                "default_branch": repo_meta.default_branch or "",
                "languages": languages,
                "primary_language": primary_language,
                "topics": repo_meta.topics or [],
            }
        except Exception as meta_exc:
            logger.warning(
                "[code_intelligence] failed to prefetch repo metadata: %r",
                meta_exc,
            )

        max_retries = len(self.groq_rotator.keys) if self.groq_rotator else 1
        retry_count = 0
        hallucination_retries = 0
        MAX_HALLUCINATION_RETRIES = 2

        while retry_count < max_retries:
            try:
                all_tools = build_tools(repo_url, vcs)
                model_tools = [
                    tool for tool in all_tools
                    if getattr(tool, "name", "") not in DETERMINISTIC_PREFETCH_TOOLS
                ]
                llm = self.build_llm()
                agent = create_agent(
                    llm,
                    tools=model_tools,
                    system_prompt=SYSTEM_PROMPT,
                    response_format=ArchitectureReport,
                )

                async with vcs.sandbox(repo_url, settings.GITHUB_TOKEN) as sandbox_vcs:
                    prefetched_deterministic = await self._prefetch_deterministic_inputs(all_tools)

                    result = await asyncio.wait_for(
                        agent.ainvoke({"messages": [
                            {
                                "role": "user",
                                "content": (
                                    f"Analyze this repository: {repo_url}\n\n"
                                    "Trusted pre-fetched repository metadata:\n"
                                    f"{json.dumps(prefetched_meta, ensure_ascii=False)}\n\n"
                                    "Trusted deterministic analysis (already precomputed):\n"
                                    f"{json.dumps(prefetched_deterministic, ensure_ascii=False)}\n\n"
                                    "Use these precomputed results first and avoid rerunning the same deterministic tools unless strictly necessary.\n\n"
                                    "Use repository tools to validate and complete all ArchitectureReport fields."
                                ),
                            }
                        ]}),
                        timeout=1200,
                    )

                self._save_raw_output(result, repo_url)

                # Hallucination guard
                tool_call_count = self._count_tool_calls(result)
                tool_call_names = self._extract_tool_call_names(result)
                has_required_discovery = bool(
                    {
                        "search_files",
                        "read_file",
                        "list_files",
                        "search_code",
                    } & tool_call_names
                )
                if tool_call_count == 0:
                    hallucination_retries += 1
                    logger.warning(
                        "[code_intelligence] 0 tool calls made — possible hallucination "
                        "(attempt %d/%d)", hallucination_retries, MAX_HALLUCINATION_RETRIES
                    )
                    if hallucination_retries <= MAX_HALLUCINATION_RETRIES:
                        continue
                    raise RuntimeError("Agent repeatedly skipped tool calls")
                if not has_required_discovery:
                    hallucination_retries += 1
                    logger.warning(
                        "[code_intelligence] required analysis tools missing "
                        "(discovery=%s, calls=%s) (attempt %d/%d)",
                        has_required_discovery,
                        sorted(tool_call_names),
                        hallucination_retries,
                        MAX_HALLUCINATION_RETRIES,
                    )
                    if hallucination_retries <= MAX_HALLUCINATION_RETRIES:
                        continue
                    raise RuntimeError(
                        "Agent did not execute required analysis tools"
                    )

                return {"architecture_report": self._parse_response(result)}

            except asyncio.TimeoutError:
                # The outer wait_for(1200) fired — the whole run took too long.
                # No point retrying with the same model/timeout; raise immediately.
                logger.error(
                    "[code_intelligence] agent timed out after 1200s — "
                    "consider reducing tool calls or switching to a faster model"
                )
                raise

            except asyncio.CancelledError:
                # A subtask was cancelled (e.g. aiohttp socket timeout mid-stream).
                # This is transient — worth one retry.
                logger.warning("[code_intelligence] CancelledError — retrying once")
                retry_count += 1
                continue

            except Exception as exc:
                if self.groq_rotator and self.groq_rotator.is_rate_limit_error(exc):
                    self.groq_rotator.mark_key_exhausted()
                    if self.groq_rotator.get_next_available_key():
                        logger.warning("[code_intelligence] rate limit, rotating key")
                        retry_count += 1
                        continue
                    raise RuntimeError("All Groq API keys are rate-limited")

                logger.error("[code_intelligence] agent failed: %s", exc)
                raise

    def _count_tool_calls(self, result: dict) -> int:
        count = 0
        for msg in result.get("messages", []):
            # LangGraph AIMessage with tool_calls list
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                count += len(msg.tool_calls)
            # Some models emit tool_use blocks inside content list
            content = getattr(msg, "content", "")
            if isinstance(content, list):
                count += sum(
                    1 for block in content
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                )
        return count

    def _extract_tool_call_names(self, result: dict) -> set[str]:
        names: set[str] = set()
        for msg in result.get("messages", []):
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                for call in msg.tool_calls:
                    if isinstance(call, dict):
                        name = call.get("name")
                        if name:
                            names.add(str(name))
            content = getattr(msg, "content", "")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        name = block.get("name")
                        if name:
                            names.add(str(name))
        return names

    def _normalize_architecture_type(self, raw_value: Any, service_count: int) -> ArchitectureType:
        raw_text = "" if raw_value is None else str(raw_value).strip().lower()
        if service_count >= 2:
            if not raw_text or raw_text == "unknown" or "unknown" in raw_text:
                return ArchitectureType.MICROSERVICES
            if "microservices" in raw_text:
                return ArchitectureType.MICROSERVICES

        if "monolith" in raw_text:
            return ArchitectureType.MONOLITH
        if "serverless" in raw_text:
            return ArchitectureType.SERVERLESS
        if "static" in raw_text:
            return ArchitectureType.STATIC
        if "microservices" in raw_text:
            return ArchitectureType.MICROSERVICES
        return ArchitectureType.UNKNOWN

    def _extract_architecture_report_args(self, result: dict) -> dict[str, Any] | None:
        """Extract ArchitectureReport arguments from tool call metadata or TOOLCALL payload."""
        def _parse_payload(text: str) -> Any | None:
            return self._parse_json_like_payload(text)

        messages = result.get("messages", []) or []
        for msg in reversed(messages):
            tool_calls = getattr(msg, "tool_calls", None) or []
            for call in reversed(tool_calls):
                if not isinstance(call, dict):
                    continue
                if call.get("name") != "ArchitectureReport":
                    continue
                args = call.get("args")
                if isinstance(args, dict):
                    return args
                if isinstance(args, str):
                    try:
                        parsed = json.loads(args)
                        if isinstance(parsed, dict):
                            return parsed
                    except Exception:
                        pass

            content = getattr(msg, "content", "")
            if isinstance(content, str) and "<TOOLCALL>" in content and "ArchitectureReport" in content:
                wrapped = re.search(r"<TOOLCALL>(.*)</TOOLCALL>", content, re.DOTALL)
                payload = wrapped.group(1).strip() if wrapped else ""
                if not payload:
                    continue
                parsed_payload = _parse_payload(payload)
                if parsed_payload is None:
                    continue

                if isinstance(parsed_payload, list):
                    for item in parsed_payload:
                        if isinstance(item, dict) and item.get("name") == "ArchitectureReport":
                            args = item.get("arguments")
                            if isinstance(args, dict):
                                return args
                            if isinstance(args, str):
                                try:
                                    parsed = json.loads(args)
                                    if isinstance(parsed, dict):
                                        return parsed
                                except Exception:
                                    pass
                elif isinstance(parsed_payload, dict) and parsed_payload.get("name") == "ArchitectureReport":
                    args = parsed_payload.get("arguments")
                    if isinstance(args, dict):
                        return args
                    if isinstance(args, str):
                        try:
                            parsed = json.loads(args)
                            if isinstance(parsed, dict):
                                return parsed
                        except Exception:
                            pass

        return None

    def _parse_json_like_payload(self, text: str) -> Any | None:
        """Parse JSON-like model payloads, including TOOLCALL wrappers and bare ${VAR} tokens."""
        if not isinstance(text, str):
            return None

        cleaned = re.sub(r"```(?:json)?\s*|\s*```", "", text).strip()
        if not cleaned:
            return None

        candidates = [cleaned]
        if cleaned.startswith("<TOOLCALL>") and cleaned.endswith("</TOOLCALL>"):
            candidates.append(cleaned[len("<TOOLCALL>"):-len("</TOOLCALL>")].strip())
        elif "<TOOLCALL>" in cleaned and "</TOOLCALL>" in cleaned:
            wrapped = re.search(r"<TOOLCALL>(.*)</TOOLCALL>", cleaned, re.DOTALL)
            if wrapped:
                candidates.append(wrapped.group(1).strip())

        for candidate in candidates:
            for parser in (json.loads, yaml.safe_load):
                try:
                    parsed = parser(candidate)
                    if parsed is not None:
                        return parsed
                except Exception:
                    continue

            sanitized = re.sub(
                r'(?<!["\'])\$\{[A-Za-z_][A-Za-z0-9_]*\}(?!["\'])',
                lambda m: f'"{m.group(0)}"',
                candidate,
            )
            if sanitized != candidate:
                for parser in (json.loads, yaml.safe_load):
                    try:
                        parsed = parser(sanitized)
                        if parsed is not None:
                            return parsed
                    except Exception:
                        continue

        return None

    def _extract_tool_json_artifacts(self, result: dict) -> dict[str, Any]:
        """Collect JSON artifacts emitted by tools so we can merge missing report fields."""
        artifacts: dict[str, Any] = {}

        def _try_load_json(text: Any) -> dict[str, Any] | list[Any] | None:
            if not isinstance(text, str):
                return None
            raw = text.strip()
            if not raw:
                return None
            for candidate in (raw, re.sub(r"```(?:json)?\s*|\s*```", "", raw).strip()):
                for parser in (json.loads, yaml.safe_load):
                    try:
                        parsed = parser(candidate)
                        if isinstance(parsed, (dict, list)):
                            return parsed
                    except Exception:
                        continue
            return None

        for msg in result.get("messages", []) or []:
            parsed = _try_load_json(getattr(msg, "content", ""))
            if isinstance(parsed, dict):
                for key in ("services_edges", "depends_on_edges", "external_services", "service_count", "service_names"):
                    if key in parsed and key not in artifacts:
                        artifacts[key] = parsed[key]
                # Keep the first useful artifact set; tool messages are ordered.
                if "depends_on_edges" in artifacts or "external_services" in artifacts:
                    break

        return artifacts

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
            timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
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
                        {
                            "type": type(m).__name__,
                            "content": getattr(m, "content", str(m)),
                            "tool_calls": getattr(m, "tool_calls", None),
                            "additional_kwargs": getattr(m, "additional_kwargs", None),
                        }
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
        data = self._extract_architecture_report_args(result)
        tool_artifacts = self._extract_tool_json_artifacts(result)

        if "structured_response" in result and isinstance(
            result["structured_response"], ArchitectureReport
        ):
            architecture_report = result["structured_response"]
            logger.info("[code_intelligence] received structured ArchitectureReport")

        elif "structured_response" in result and isinstance(result["structured_response"], dict):
            data = result["structured_response"]

        elif "messages" in result and result["messages"] and data is None:
            last_msg = result["messages"][-1]
            raw = last_msg.content if hasattr(last_msg, "content") else str(last_msg)

            parsed_payload = self._parse_json_like_payload(raw)
            try:
                data = parsed_payload
                if (
                    isinstance(data, dict)
                    and data.get("name") == "ArchitectureReport"
                    and isinstance(data.get("arguments"), dict)
                ):
                    data = data["arguments"]
                elif (
                    isinstance(data, list)
                    and data
                    and isinstance(data[0], dict)
                    and data[0].get("name") == "ArchitectureReport"
                    and isinstance(data[0].get("arguments"), dict)
                ):
                    data = data[0]["arguments"]
                elif isinstance(data, list):
                    arch_item = next(
                        (item for item in data if isinstance(item, dict) and item.get("name") == "ArchitectureReport"),
                        None,
                    )
                    if arch_item and isinstance(arch_item.get("arguments"), dict):
                        data = arch_item["arguments"]
            except TypeError:
                data = None

            if data is None:
                logger.warning(
                    "[code_intelligence] could not parse ArchitectureReport payload; using artifact/default fallback. Raw: %s",
                    str(raw)[:1000],
                )
                data = {}

        if isinstance(data, dict):
            if not data.get("services_edges") and tool_artifacts.get("depends_on_edges"):
                data["services_edges"] = tool_artifacts.get("depends_on_edges", [])
            if not data.get("external_services") and tool_artifacts.get("external_services"):
                data["external_services"] = tool_artifacts.get("external_services", [])

        if data is not None and architecture_report is None:
            try:

                runtime_versions = {}
                dependencies = {}

                def _normalize_mapping_values(value: Any) -> dict[str, str]:
                    if not isinstance(value, dict):
                        return {}
                    normalized: dict[str, str] = {}
                    for key, item in value.items():
                        if isinstance(item, list):
                            normalized[str(key)] = ", ".join(str(entry) for entry in item if entry is not None)
                        else:
                            normalized[str(key)] = str(item)
                    return normalized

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

                raw_frameworks = _normalize_mapping_values(data.get("frameworks", {}))
                raw_package_managers = _normalize_mapping_values(data.get("package_managers", {}))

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

                # Canonicalize frameworks/package_managers to language -> value(s).
                # LLM output may be service-keyed and may contain language labels as framework values.
                generic_framework_tokens = {
                    "python",
                    "go",
                    "java",
                    "javascript",
                    "typescript",
                    "php",
                    "ruby",
                    "rust",
                    "c#",
                    "c++",
                    "c",
                    "elixir",
                    "kotlin",
                    "swift",
                    "shell",
                }

                service_lang_by_name: dict[str, str] = {}
                for svc in services:
                    name = str(svc.get("name", "")).strip()
                    lang = str(svc.get("language", "")).strip()
                    if name and lang:
                        service_lang_by_name[name] = lang

                language_tokens = {
                    str(lang).strip().lower()
                    for lang in data.get("languages", [])
                    if isinstance(lang, str) and str(lang).strip()
                }
                language_tokens.update({lang.lower() for lang in service_lang_by_name.values()})
                language_case_map: dict[str, str] = {}
                for lang in data.get("languages", []):
                    if isinstance(lang, str) and lang.strip():
                        language_case_map.setdefault(lang.strip().lower(), lang.strip())
                for lang in service_lang_by_name.values():
                    if lang:
                        language_case_map.setdefault(lang.lower(), lang)

                frameworks_by_language: dict[str, set[str]] = {}
                package_managers_by_language: dict[str, set[str]] = {}

                def _target_language(key: str) -> str | None:
                    if key in service_lang_by_name:
                        return service_lang_by_name[key]
                    key_lower = key.lower()
                    if key_lower in language_tokens:
                        return language_case_map.get(key_lower, key)
                    return None

                for key, framework_value in raw_frameworks.items():
                    lang = _target_language(str(key))
                    if not lang:
                        continue
                    fw = str(framework_value).strip()
                    if not fw:
                        continue
                    if fw.lower() in generic_framework_tokens:
                        continue
                    frameworks_by_language.setdefault(lang, set()).add(fw)

                for svc in services:
                    lang = str(svc.get("language", "")).strip()
                    fw = str(svc.get("framework", "")).strip()
                    if not lang or not fw:
                        continue
                    if fw.lower() in generic_framework_tokens:
                        continue
                    frameworks_by_language.setdefault(lang, set()).add(fw)

                for key, manager_value in raw_package_managers.items():
                    lang = _target_language(str(key))
                    if not lang:
                        continue
                    pm = str(manager_value).strip()
                    if not pm:
                        continue
                    package_managers_by_language.setdefault(lang, set()).add(pm)

                default_package_manager_by_language = {
                    "python": "pip",
                    "javascript": "npm",
                    "typescript": "npm",
                    "go": "go modules",
                    "java": "maven",
                    "kotlin": "gradle",
                    "c#": "nuget",
                    "php": "composer",
                    "ruby": "bundler",
                    "rust": "cargo",
                }
                for lang in language_tokens:
                    if lang not in default_package_manager_by_language:
                        continue
                    existing = next(
                        (values for language_key, values in package_managers_by_language.items() if language_key.lower() == lang),
                        set(),
                    )
                    if not existing:
                        canonical_lang = language_case_map.get(lang, lang.title())
                        package_managers_by_language.setdefault(canonical_lang, set()).add(
                            default_package_manager_by_language[lang]
                        )

                frameworks = {
                    lang: ", ".join(sorted(values))
                    for lang, values in frameworks_by_language.items()
                    if values
                }
                package_managers = {
                    lang: ", ".join(sorted(values))
                    for lang, values in package_managers_by_language.items()
                    if values
                }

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

                if not services_edges and isinstance(tool_artifacts.get("depends_on_edges"), list):
                    for edge_data in tool_artifacts.get("depends_on_edges", []):
                        if not isinstance(edge_data, dict):
                            continue
                        try:
                            services_edges.append(ServiceEdge(
                                service_from=edge_data.get("service_from", ""),
                                service_to=edge_data.get("service_to", ""),
                                protocol=edge_data.get("protocol", "http"),
                                frequency_per_sec=float(edge_data.get("frequency_per_sec", 1.0)),
                                data_size_kb=float(edge_data.get("data_size_kb", 5.0)),
                                is_critical=edge_data.get("is_critical", True),
                                communication_pattern=edge_data.get("communication_pattern", "sync_http"),
                                avg_latency_ms=float(edge_data.get("avg_latency_ms", 50.0)),
                                p99_latency_ms=float(edge_data.get("p99_latency_ms", 100.0)),
                                request_size_kb=float(edge_data.get("request_size_kb", 2.0)),
                                response_size_kb=float(edge_data.get("response_size_kb", 2.0)),
                            ))
                        except Exception as e:
                            logger.warning(f"Failed to parse inferred service edge: {e}")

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

                # Aggregate root-level dependencies from service dependencies when missing.
                inferred_dependencies = dict(dependencies)
                if not inferred_dependencies:
                    for svc in services:
                        svc_deps = svc.get("dependencies", {})
                        if isinstance(svc_deps, dict):
                            for dep_name, dep_version in svc_deps.items():
                                if dep_name and dep_name not in inferred_dependencies:
                                    inferred_dependencies[str(dep_name)] = (
                                        str(dep_version) if dep_version is not None else "unknown"
                                    )

                # Infer external services from service names/frameworks when model omits them.
                external_services = data.get("external_services", [])
                if not external_services:
                    external_services = []
                    seen_external: set[str] = set()
                    external_rules = [
                        ("postgres", "database"),
                        ("mysql", "database"),
                        ("mongo", "database"),
                        ("redis", "cache"),
                        ("valkey", "cache"),
                        ("memcached", "cache"),
                        ("kafka", "queue"),
                        ("rabbitmq", "queue"),
                        ("sqs", "queue"),
                        ("pubsub", "queue"),
                        ("opensearch", "search"),
                        ("elasticsearch", "search"),
                        ("jaeger", "tracing"),
                        ("zipkin", "tracing"),
                        ("prometheus", "monitoring"),
                        ("grafana", "monitoring"),
                    ]
                    for svc in services:
                        svc_name = str(svc.get("name", ""))
                        haystack = " ".join(
                            [
                                svc_name,
                                str(svc.get("framework", "")),
                                str(svc.get("language", "")),
                                str(svc.get("path", "")),
                            ]
                        ).lower()
                        for token, svc_type in external_rules:
                            if token in haystack:
                                dedupe_key = f"{svc_type}:{svc_name}"
                                if dedupe_key not in seen_external:
                                    external_services.append(
                                        {"type": svc_type, "name": svc_name, "version": ""}
                                    )
                                    seen_external.add(dedupe_key)
                                break

                if not external_services and isinstance(tool_artifacts.get("external_services"), list):
                    external_services = tool_artifacts.get("external_services", [])

                has_compose = data.get("has_compose", False)
                if not has_compose and len(services) >= 2:
                    has_compose = True

                has_dockerfile = data.get("has_dockerfile", False)
                if not has_dockerfile and (build_tool == "docker" or has_compose):
                    has_dockerfile = True

                compose_path = data.get("compose_path", "")
                if not compose_path and has_compose:
                    compose_path = "docker-compose.yml"

                top_exposed_ports = data.get("exposed_ports", [])
                if not top_exposed_ports:
                    port_set: set[int] = set()
                    for svc in services:
                        for p in svc.get("exposed_ports", []):
                            if isinstance(p, int):
                                port_set.add(p)
                    top_exposed_ports = sorted(port_set)

                # Compute workload profiles from services and edges
                services_workload_profiles = []
                if (data.get("architecture_type") == "microservices" or len(services) >= 2) and services:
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
                    frameworks        = frameworks,
                    package_managers  = package_managers,
                    runtime_versions  = runtime_versions,
                    architecture_type = self._normalize_architecture_type(
                        data.get("architecture_type", ""), len(services)
                    ),
                    services          = services,
                    services_edges    = services_edges,
                    services_workload_profiles = services_workload_profiles,
                    dependencies      = inferred_dependencies,
                    required_env_vars = data.get("required_env_vars", []),
                    Optional_env_vars = data.get("Optional_env_vars", []),
                    exposed_ports     = top_exposed_ports,
                    external_services = external_services,
                    entry_point       = data.get("entry_point", ""),
                    start_command     = data.get("start_command", ""),
                    build_command     = data.get("build_command", ""),
                    build_output_dir  = data.get("build_output_dir", ""),
                    health_endpoint   = data.get("health_endpoint"),
                    health_port       = data.get("health_port", 0),
                    test_command      = data.get("test_command"),
                    test_framework    = data.get("test_framework"),
                    has_dockerfile    = has_dockerfile,
                    has_compose       = has_compose,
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
                    compose_path      = compose_path,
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
                    "[code_intelligence] JSON parse failed while building ArchitectureReport: %s",
                    exc,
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