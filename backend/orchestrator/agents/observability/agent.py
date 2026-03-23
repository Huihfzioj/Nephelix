from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState

class ObservabilityAgent(BaseAgent):
    name = "observability"
    description = ""

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        return {}