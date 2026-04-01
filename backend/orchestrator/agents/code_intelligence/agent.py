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
}

logger = logging.getLogger(__name__)
SYSTEM_PROMPT = """
You are an expert code intelligence agent specialized in analyzing GitHub repositories.

Your goal is to deeply analyze the repository and output a precise ArchitectureReport using the provided structured format.

### Available Tools (use them when needed):
- get_repo_overview(): Get basic repo metadata (name, description, languages, topics, default branch).
- list_files(path=""): List files and directories (use empty path for root).
- read_file(path): Read the full content of a specific file.
- search_code(pattern): Search the repo for a regex pattern (use only when necessary).
- find_env_var_declarations(file): Extract environment variables from a file.

### Strict Workflow:
1. Always start by calling get_repo_overview.
2. Call list_files("") to understand the project structure.
3. Read only the most important files: pyproject.toml, requirements.txt, setup.py, Pipfile, poetry.lock, app.py, main.py, Dockerfile, docker-compose.yml, Procfile, etc.
4. Use search_code sparingly (only for ports, env vars, or framework detection if unclear).
5. Stop using tools as soon as you have enough information to fill the report confidently.

### Key Analysis Rules:

- **architecture_type**: Use one of: "monolith", "microservices", "serverless", "static", "library", "unknown".
  → If the repo is a reusable library or framework (like Flask, FastAPI, Django, React, etc.), use "library".

- **package_managers**: dict where key = manager name, value = version string.
  Example: {"pip": "24.0", "poetry": "1.8.0", "uv": "*"} or {} if none detected.

- **frameworks** and **dependencies**: Same format → {"name": "version"} with string versions.

- **services**: Usually empty [] for simple projects or monoliths. Only fill if you detect multiple deployable services.

- **external_services**: List of databases, caches, queues, etc. that the app connects to at runtime. Leave empty if none detected.

- **has_dockerfile**, **has_compose**, **has_helm_chart**, **has_terraform**: Set to true only if the files actually exist in the repository.

### Output Rules (CRITICAL):
- After gathering enough information, **stop using tools** and call the ArchitectureReport tool exactly once.
- Return **ONLY** the structured ArchitectureReport. Do not add any extra text, explanations, or markdown.
- Respect all field types:
  - architecture_type must be a valid ArchitectureType value
  - All version fields must be strings
  - Use null / None for optional fields when not applicable
  - Use empty lists and empty dicts when no data

Here is the exact structure you must follow:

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
  "build_command": "",
  "build_output_dir": "",
  "health_endpoint": "/health",
  "health_port": 0,
  "test_command": "pytest",
  "test_framework": "pytest",
  "has_dockerfile": false,
  "has_compose": false,
  "has_helm_chart": false,
  "has_terraform": false
}

Now analyze the repository: {repo_url}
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
      temperature=0
  )

  async def _execute(self, state: PipelineState) -> dict[str, Any]:
    repo_url = state.repo_url
    vcs = GitHubAdapter(settings.GITHUB_TOKEN)
    """
    if not vcs.clone(repo_url):
      raise RuntimeError(f"Failed to clone {repo_url}")
    if not vcs.verify():
      raise RuntimeError("Sandbox verification failed")"""
    tools = build_tools(repo_url, vcs)
    llm = self.build_llm()
    agent = create_agent(llm, tools=tools, system_prompt=SYSTEM_PROMPT, response_format=ArchitectureReport)
    try:
      result = await asyncio.wait_for(
          agent.ainvoke({
                "messages": [{"role": "user", "content": f"Analyze this repository: {repo_url}"}]
            }),
          timeout=600
      )
    finally:
      vcs.destroy()
    
    architecture_report = None
    if "structured_response" in result and isinstance(result["structured_response"], ArchitectureReport):
        architecture_report = result["structured_response"]
        print("Successfully received structured ArchitectureReport from agent")

    #Fallback 
    elif "messages" in result and result["messages"]:
        last_msg = result["messages"][-1]
        raw = last_msg.content if hasattr(last_msg, 'content') else str(last_msg)
        
        # Clean up possible markdown or extra text
        raw = re.sub(r"```(?:json)?\s*|\s*```", "", raw).strip()
        
        # Try to extract JSON object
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
                    data.get("architecture_type", ""), ArchitectureType.MONOLITH
                ),
                entry_point       = data.get("entry_point", ""),
                exposed_ports     = data.get("exposed_ports", []),
                start_command     = data.get("start_command", ""),
                dependencies      = data.get("dependencies", {}),
                required_env_vars = data.get("required_env_vars", []),
                health_endpoint   = data.get("health_endpoint"),
                test_command      = data.get("test_command"),
                test_framework    = data.get("test_framework"),
            )
            print("Parsed JSON from last message content")
        except (json.JSONDecodeError, TypeError) as exc:
            logger.error("[code_intelligence] JSON parse failed: %s\nRaw: %s", exc, raw[:1000])
            raise

    if architecture_report is None:
        raise ValueError("Failed to extract ArchitectureReport from agent result")

    return {
        "architecture_report": architecture_report
    }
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