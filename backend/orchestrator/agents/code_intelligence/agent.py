from typing import Any 
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator
import logging
from uuid import uuid4
import re
import json
import asyncio
from langchain_groq import ChatGroq
from langchain.agents import create_agent
from langchain_ollama import ChatOllama
from backend.shared.config import settings
from backend.vcs_adapter.github import GitHubAdapter
from backend.orchestrator.agents.code_intelligence.tools import build_tools

ARCH_MAP = {
    "monolith":      ArchitectureType.MONOLITH,
    "microservices": ArchitectureType.MICROSERVICES,
    "serverless":    ArchitectureType.SERVERLESS,
    "static":        ArchitectureType.STATIC,
    "library":       ArchitectureType.LIBRARY,    
    "unknown":       ArchitectureType.UNKNOWN
}

logger = logging.getLogger(__name__)
SYSTEM_PROMPT = r"""
You are an expert code intelligence agent. Your job is to analyze a GitHub repository
and produce a complete, accurate ArchitectureReport.

## Tools available
- get_repo_overview()         — repo metadata: languages, description, topics, stars
- list_files(path="")         — list files under a path (empty = repo root)
- search_files(pattern)       — find files by glob e.g. "Dockerfile", "*.tf", "**/*.yml"
- read_file(path)             — read a file's content
- search_code(pattern)        — grep file contents with a regex pattern
- find_env_var_declarations(source_file) — extract env var names from a source file

## Your goal
Gather enough information to fill every field in the ArchitectureReport confidently.
You decide which tools to call, in which order, and when to stop.

## What you must determine

**Languages** — use title case: "Python" not "python", "JavaScript" not "javascript"

**architecture_type** — choose exactly one:
- "library"      → the repo IS a reusable package published to PyPI/npm/etc (e.g. Flask itself, React itself)
- "monolith"     → a single deployable app (uses a framework, has an entry point)
- "microservices"→ multiple independent services (docker-compose with 2+ services, multiple apps)
- "serverless"   → serverless.yml, AWS Lambda handlers, cloud functions
- "static"       → frontend only, no backend (HTML/CSS/JS, no server)
- "unknown"      → cannot determine

**services** — ONLY populate for "microservices" architecture. Leave [] for all other types including "library".

**entry_point** — the file that starts the application. Empty string "" for libraries.

**start_command** — how to run the app (e.g. "python app.py"). Empty string "" for libraries.

**build_tool** — the primary tool used to install/build:
- Python project with requirements.txt or setup.py → "pip"
- Python project with pyproject.toml + poetry → "poetry"
- Node.js → "npm" or "yarn"
- Has Dockerfile → "docker"
- Java Maven → "maven", Gradle → "gradle"
- Never leave blank if a manifest was found

**package_managers** — only include if the version is explicitly stated in a config file.
Do NOT guess or invent versions. If the version is unknown use "latest".
Example: {"pip": "latest"} not {"pip": "22.0.4"}

**deployment_target** — always set one of these, never leave blank:
- "container" → Dockerfile exists
- "function"  → serverless.yml or cloud function handlers exist  
- "static"    → frontend only
- "vm"        → everything else including libraries

**ci_cd_config_path** — must be the exact file path, not a directory.
If search_files(".github/workflows/*.yml") returns ".github/workflows/tests.yml",
then ci_cd_config_path = ".github/workflows/tests.yml" not ".github/workflows"

**base_image** — only set if you actually read a Dockerfile and found a FROM line.
Never guess. Use "" if no Dockerfile exists.

**exposed_ports** — only integers explicitly found in code or config. Never guess.

**required_env_vars** — only variable names you actually found via search_code or
find_env_var_declarations. Never guess or infer from context.

**min_cpu / min_memory** — infer from framework:
- Flask, FastAPI, Express (lightweight) → cpu "0.25", memory "256Mi"
- Django, Spring, .NET (heavy)          → cpu "0.5",  memory "512Mi"
- Library (no runtime)                  → cpu "0.25", memory "256Mi"

## Strict field rules
- Language names are always title case: "Python", "JavaScript", "Go", "Ruby"
- All versions are strings, never numbers
- "" for unknown strings, [] for empty lists, {} for empty dicts, 0 for unknown ints
- null only for: health_endpoint, test_command, test_framework when truly absent
- Never hallucinate values — if you did not observe it in a tool result, do not include it
- ci_cd_platform values: "github_actions", "gitlab_ci", "circleci", "jenkins", "azure_devops", or ""

## Output
Call the ArchitectureReport tool exactly once when done. No text before or after it.
"""
#TODO : ensure that the search_code function works 
#TODO : ensure that the react agent extracts all relevant info in every run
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
        api_keys = [key for key in api_keys if key]
        
        if not api_keys:
            raise ValueError("No Groq API keys configured in settings")
        
        self.groq_rotator = GroqKeyRotator(keys=api_keys)
 
    def build_llm(self):
        """Build LLM with current active key."""
        current_key = self.groq_rotator.get_current_key()
        return ChatGroq(
            api_key=current_key,
            model="llama-3.3-70b-versatile",
            temperature=0,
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
                        timeout=600,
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
                architecture_report = ArchitectureReport(
                    languages         = data.get("languages", []),
                    primary_language  = data.get("primary_language", ""),
                    frameworks        = data.get("frameworks", {}),
                    package_managers  = data.get("package_managers", {}),
                    runtime_versions  = data.get("runtime_versions", {}),
                    architecture_type = ARCH_MAP.get(
                        data.get("architecture_type", ""), ArchitectureType.UNKNOWN
                    ),
                    services          = data.get("services", []),
                    dependencies      = data.get("dependencies", {}),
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
                    build_tool        = data.get("build_tool", ""),
                    min_replicas      = data.get("min_replicas", 1),
                    min_cpu           = data.get("min_cpu", "0.25"),
                    min_memory        = data.get("min_memory", "256Mi"),
                    ci_cd_platform    = data.get("ci_cd_platform", ""),
                    ci_cd_config_path = data.get("ci_cd_config_path", ""),
                    deployment_target = data.get("deployment_target", ""),
                    base_image        = data.get("base_image", ""),
                    dockerfile_path   = data.get("dockerfile_path", ""),
                    compose_path      = data.get("compose_path", ""),
                    healthcheck_path  = data.get("healthcheck_path", ""),
                    volume_mounts     = data.get("volume_mounts", []),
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
            repo_url="https://github.com/pallets/flask",
            run_id=str(uuid4()),
            user_id="test_user"
        )

        result = await agent._execute(state)
        print(result)

    asyncio.run(main())