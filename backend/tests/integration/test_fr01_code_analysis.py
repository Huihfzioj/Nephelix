
import pytest
from uuid import uuid4
from backend.orchestrator.agents.code_intelligence.agent import CodeIntelligenceAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType
from backend.vcs_adapter.github import GitHubAdapter
from backend.vcs_adapter.base import RepoFile, RepoMeta, ExecResult


class MockGitHubAdapter(GitHubAdapter):

    def __init__(self, token: str = ""):
        # skip GitHubAdapter.__init__ entirely — no Azure, no ACI client
        self.token          = token
        self.container_name = None
        self.clone_succeeded = False

    # ── sandbox lifecycle ──────────────────────────────────────────────────

    def clone(self, url: str, token: str = "") -> bool:
        self.clone_succeeded = True
        return True

    def verify(self) -> bool:
        return True

    def destroy(self) -> None:
        pass

    def exec(self, cmd: list[str], timeout: int = 10) -> ExecResult:
        return ExecResult(
            stdout="app.py: app.run(port=5000)",
            stderr="",
            exit_code=0,
        )

    # ── API methods — signatures must match BaseVCSAdapter exactly ─────────

    async def get_repo_meta(self, repo_url: str) -> RepoMeta:
        return RepoMeta(
            name           = "flask",
            description    = "A simple web framework",
            topics         = ["web", "python"],
            default_branch = "main",
            languages      = {"Python": 90000, "HTML": 5000},
            stars          = 1000,
            is_fork        = False,
        )

    async def list_files(self, repo_url: str, path: str = "") -> list[RepoFile]:
        all_files = [
            RepoFile(path="app.py"),
            RepoFile(path="requirements.txt"),
            RepoFile(path="tests/test_app.py"),
            RepoFile(path=".env.example"),
        ]
        if path:
            return [f for f in all_files if f.path.startswith(path)]
        return all_files

    async def read_file(self, repo_url: str, path: str) -> str | None:
        files = {
            "requirements.txt": "flask==2.3.0\ngunicorn==21.0.0\n",
            "app.py": (
                "from flask import Flask\n"
                "import os\n"
                "app = Flask(__name__)\n"
                "DATABASE_URL = os.getenv('DATABASE_URL')\n"
                "SECRET_KEY = os.getenv('SECRET_KEY')\n"
                "\n"
                "@app.route('/health')\n"
                "def health(): return 'ok'\n"
                "\n"
                "if __name__ == '__main__':\n"
                "    app.run(port=5000)\n"
            ),
            ".env.example": "DATABASE_URL=\nSECRET_KEY=\n",
        }
        return files.get(path)

    async def find_files(self, repo_url: str, pattern: str) -> list[RepoFile]:
        import fnmatch
        all_files = await self.list_files(repo_url)
        return [f for f in all_files if fnmatch.fnmatch(f.path, pattern)]

    async def search_code(self, repo_url: str, pattern: str) -> list[str]:
        return [
            "app.py:app.run(port=5000)",
            "app.py:DATABASE_URL = os.getenv('DATABASE_URL')",
        ]

# ─────────────────────────────────────────────
# Patch the agent to use mock adapter
# ─────────────────────────────────────────────
@pytest.fixture
def patched_agent(monkeypatch):
    monkeypatch.setattr(
        "backend.orchestrator.agents.code_intelligence.agent.GitHubAdapter",
        lambda token: MockGitHubAdapter(token),
    )
    return CodeIntelligenceAgent()


# ─────────────────────────────────────────────
# Integration Test
# ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_code_intelligence_agent_basic(patched_agent):
    state = PipelineState(
        repo_url="https://github.com/pallets/flask",
        run_id=str(uuid4()),
        user_id="test_user"
    )

    result = await patched_agent._execute(state)
    
    # Extract the actual report from the dict returned by _execute
    assert "architecture_report" in result
    report: ArchitectureReport = result["architecture_report"]

    # ───────── Assertions ─────────
    assert report is not None

    # Language detection
    assert "Python" in report.languages

    # Primary language
    assert report.primary_language.lower() == "python"

    # Architecture type (now it's an Enum member)
    assert report.architecture_type in [
        ArchitectureType.MONOLITH,
        ArchitectureType.MICROSERVICES,
        ArchitectureType.SERVERLESS,
        ArchitectureType.STATIC,
        ArchitectureType.LIBRARY,
        ArchitectureType.UNKNOWN
    ]

    # For Flask itself we expect LIBRARY
    assert report.architecture_type == ArchitectureType.LIBRARY

    # Entry point, start_command, etc.
    assert isinstance(report.entry_point, str)
    assert isinstance(report.start_command, str)

    # Dependencies
    assert isinstance(report.dependencies, dict)
    assert len(report.dependencies) > 0

    # Exposed ports (from your mock)
    assert isinstance(report.exposed_ports, list)
    if report.exposed_ports:
        assert 5000 in report.exposed_ports

    # Env vars
    assert isinstance(report.required_env_vars, list)
    assert "DATABASE_URL" in report.required_env_vars or "SECRET_KEY" in report.required_env_vars

    # New fields from your schema
    assert isinstance(report.services, list)
    assert isinstance(report.external_services, list)
    assert isinstance(report.has_dockerfile, bool)
    assert isinstance(report.has_compose, bool)