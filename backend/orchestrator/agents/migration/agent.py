from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState

class MigrationAgent(BaseAgent):
    name = "migration"
    description = ""

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        return {}