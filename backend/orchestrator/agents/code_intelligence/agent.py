from typing import Any 
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType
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
You are an expert code intelligence agent specialized in analyzing GitHub repositories.
 
Your goal is to deeply analyze the repository and output a precise ArchitectureReport.
 
### Available Tools:
- get_repo_overview(): Get basic repo metadata (name, description, languages, topics, default branch).
- list_files(path=""): List files and directories (use empty path for root).
- search_files(pattern): Search for files using glob patterns (e.g. "*.py", "Dockerfile").
- read_file(path): Read the full content of a specific file.
- search_code(pattern): Search actual file content using regex (grep).
- find_env_var_declarations(source_file): Extract env vars from a specific file.
 
### Mandatory Workflow — follow every step, in order:
 
STEP 1 : call get_repo_overview()
STEP 2 : call list_files("") to see the root structure
STEP 3 : call search_files("requirements.txt"), search_files("Dockerfile"),
         search_files("docker-compose.yml"), search_files("Procfile"),
         search_files("Chart.yaml"), search_files("*.tf"),
         search_files(".github/workflows/*.yml"),
         search_files(".gitlab-ci.yml"), search_files(".circleci/config.yml"),
         search_files("Jenkinsfile"), search_files("azure-pipelines.yml")
STEP 4 : read every manifest that exists:
         requirements.txt, pyproject.toml, setup.py, package.json,
         go.mod, Cargo.toml, pom.xml, build.gradle, Gemfile
STEP 5 : read the main entry point file (app.py, main.py, index.js, server.py, etc.)
STEP 6 : call search_code("app\.run\(|uvicorn\.run\(|listen\(|\.listen\(")
         to find the start command and port
STEP 7 : call search_code("os\.getenv|os\.environ") to find environment variable usage
STEP 8 : call find_env_var_declarations on the main entry point file
STEP 9 : if Dockerfile exists, call read_file on its path to extract:
         FROM (base image), EXPOSE, CMD/ENTRYPOINT, WORKDIR, multi-stage builds
STEP 10: if docker-compose.yml exists, call read_file on it to extract:
         services, volumes, ports, environment variables
STEP 11: if a CI/CD config was found in STEP 3, call read_file on it to extract:
         build steps, test commands, deployment targets, registry pushes
STEP 12: stop and output the ArchitectureReport
 
### Key Analysis Rules:
 
- **architecture_type**: "monolith", "microservices", "serverless", "static", "library", "unknown"
  → "library" only if the repo IS the framework itself (e.g. the Flask repo, the React repo)
  → "monolith" for apps that USE a framework
 
- **entry_point**: file that starts the app (e.g. "app.py", "main.py", "index.js")
- **start_command**: how to run the app (e.g. "python app.py", "uvicorn main:app")
- **build_command**: how to build (e.g. "pip install -r requirements.txt", "npm run build")
- **build_tool**: primary build tool — "docker", "pip", "npm", "gradle", "cargo", "go", etc.
- **exposed_ports**: integers from app.run(port=X), EXPOSE X, listen(X)
- **required_env_vars**: ALL uppercase names from os.getenv(), os.environ, process.env, etc.
 
- **deployment_target**: infer from what you find:
  → has Dockerfile → "container"
  → serverless.yml or cloud functions → "function"
  → static files only (HTML/CSS/JS, no backend) → "static"
  → otherwise → "vm"
 
- **base_image**: extracted from the first FROM line in Dockerfile, e.g. "python:3.12-slim"
- **dockerfile_path**: exact path to Dockerfile, e.g. "Dockerfile" or "docker/Dockerfile"
- **compose_path**: exact path to docker-compose file, e.g. "docker-compose.yml"
- **healthcheck_path**: path to the file where the health endpoint is defined
 
- **ci_cd_platform**: detect from files found in STEP 3:
  → ".github/workflows/*.yml" → "github_actions"
  → ".gitlab-ci.yml"         → "gitlab_ci"
  → ".circleci/config.yml"   → "circleci"
  → "Jenkinsfile"            → "jenkins"
  → "azure-pipelines.yml"    → "azure_devops"
  → none found               → ""
 
- **ci_cd_config_path**: exact path to the CI/CD config file found
 
- **min_replicas**: always 1 unless docker-compose or k8s config says otherwise
- **min_cpu**: infer from framework:
  → Flask/FastAPI/Express lightweight → "0.25"
  → Django/Spring/heavy frameworks   → "0.5"
  → unknown                          → "0.25"
- **min_memory**: infer from framework:
  → Python lightweight → "256Mi"
  → Python heavy / JVM → "512Mi"
  → Node.js            → "256Mi"
  → unknown            → "256Mi"
 
- **volume_mounts**: extracted from docker-compose volumes or k8s volume definitions
 
- **package_managers**, **frameworks**, **dependencies**, **runtime_versions**:
  All use {"name": "version_string"}. Versions must always be strings.
 
- **has_dockerfile**: true only if Dockerfile found in STEP 3
- **has_compose**: true only if docker-compose.yml found in STEP 3
- **has_helm_chart**: true only if Chart.yaml found in STEP 3
- **has_terraform**: true only if a .tf file found in STEP 3
 
### Output Rules (CRITICAL):
- Complete ALL 12 steps before outputting the report.
- Call the ArchitectureReport tool exactly once, at the very end.
- No extra text, explanations, or markdown.
- Use "" for unknown string fields, [] for empty lists, {} for empty dicts, 0 for unknown ints.
- Use null only for fields explicitly marked Optional (health_endpoint, test_command, test_framework).
 
Here is the exact output structure:
 
{
  "languages": ["Python"],
  "primary_language": "Python",
  "frameworks": {"flask": "3.x"},
  "package_managers": {"pip": "24.0"},
  "runtime_versions": {"python": "3.12"},
  "architecture_type": "library",
  "services": [],
  "dependencies": {"werkzeug": "^3.0", "jinja2": "^3.1"},
  "required_env_vars": ["DATABASE_URL", "SECRET_KEY"],
  "Optional_env_vars": [],
  "exposed_ports": [5000],
  "external_services": [],
  "entry_point": "app.py",
  "start_command": "python app.py",
  "build_command": "pip install -r requirements.txt",
  "build_output_dir": "",
  "health_endpoint": "/health",
  "health_port": 0,
  "test_command": "pytest",
  "test_framework": "pytest",
  "has_dockerfile": true,
  "has_compose": false,
  "has_helm_chart": false,
  "has_terraform": false,
  "build_tool": "pip",
  "min_replicas": 1,
  "min_cpu": "0.25",
  "min_memory": "256Mi",
  "ci_cd_platform": "github_actions",
  "ci_cd_config_path": ".github/workflows/ci.yml",
  "deployment_target": "container",
  "base_image": "python:3.12-slim",
  "dockerfile_path": "Dockerfile",
  "compose_path": "",
  "healthcheck_path": "",
  "volume_mounts": []
}
"""
#TODO : ensure the automatic creation of resource groups and containers for every run
#TODO : ensure that the search_code function works 
#TODO : ensure that the react agent extracts all relevant info in every run
class CodeIntelligenceAgent(BaseAgent):
    name = "code_intelligence"
    description = "Analyzes the repository and infers architecture type, stack, and entry points."
 
    def build_llm(self):
        return ChatGroq(
            api_key=settings.GROQ_API_KEY,
            model="llama-3.3-70b-versatile",
            temperature=0,
        )
 
    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        repo_url = state.repo_url
        vcs = GitHubAdapter(settings.GITHUB_TOKEN)
 
        tools = build_tools(repo_url, vcs)
        llm = self.build_llm()
        agent = create_agent(
            llm,
            tools=tools,
            system_prompt=SYSTEM_PROMPT,
            response_format=ArchitectureReport,
        )
 
        try:
            result = await asyncio.wait_for(
                agent.ainvoke({
                    "messages": [
                        {"role": "user", "content": f"Analyze this repository: {repo_url}"}
                    ]
                }),
                timeout=600,
            )
        finally:
            vcs.destroy()
 
        architecture_report = None
 
        # ── Primary: structured response from response_format ───────────────
        if "structured_response" in result and isinstance(
            result["structured_response"], ArchitectureReport
        ):
            architecture_report = result["structured_response"]
            logger.info("[code_intelligence] received structured ArchitectureReport")
 
        # ── Fallback: parse JSON from last message ───────────────────────────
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
                    # ── new fields ──────────────────────────────────────────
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
 
        return {"architecture_report": architecture_report}
    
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