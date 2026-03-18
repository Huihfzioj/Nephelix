from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, CloudSelection, CloudProvider

class CloudSelectorAgent(BaseAgent):
    name = "cloud_selector"
    description = ""

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        return {"cloud_selection": CloudSelection(recommended=CloudProvider.AZURE, justification="placeholder")}