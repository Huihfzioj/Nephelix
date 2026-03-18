from typing import Any 
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, ArchitectureReport, ArchitectureType

class CodeIntelligenceAgent(BaseAgent):
    name = "code_intelligence"
    description = "Analyzes the repository and infers architecture type, stack, and entry points."

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
    #TODO Real LLM call here 
        return {
            "architecture_report": ArchitectureReport(
                languages         = ["python"],
                primary_language  = "python",
                frameworks        = {"python": "flask"},
                package_managers  = {"python": "pip"},
                runtime_versions  = {"python": "3.11"},
                architecture_type = ArchitectureType.MONOLITH,
                entry_point       = "app.py",
                exposed_ports     = [5000],
                start_command     = "python app.py",
                dependencies      = {"flask": "3.0.0", "sqlalchemy": "2.0.30"},  # ← dict
                required_env_vars = ["DATABASE_URL", "SECRET_KEY"],
                health_endpoint   = "/health",
                test_command      = "pytest tests/",
                test_framework    = "pytest",
            )
        }