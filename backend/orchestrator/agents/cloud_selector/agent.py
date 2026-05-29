from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, CloudSelection, CloudProvider

class CloudSelectorAgent(BaseAgent):
    name = "cloud_selector"
    description = "Resolves the target cloud provider, honouring the user's pick from the wizard."

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        preferred = getattr(state.config, "preferred_cloud", None)
        if preferred is not None:
            return {"cloud_selection": CloudSelection(
                recommended=preferred,
                justification=f"User-selected provider from pipeline config: {preferred.value}",
            )}
        return {"cloud_selection": CloudSelection(
            recommended=CloudProvider.AZURE,
            justification="No preferred_cloud set on PipelineConfig; defaulting to Azure.",
        )}