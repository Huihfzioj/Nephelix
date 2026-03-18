from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, IaCOutput

class IacGeneratorAgent(BaseAgent):
    name = "iac_generator"
    description = "Generates the required IaC files"
    required_state_keys = ["architecture_report"]
    max_generation_attempts = 3
    iac_generation_attempts = 0
    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        # TODO : real LLM call here 
        return {"iac_output": IaCOutput(dockerfile="# TODO", validation_passed=True),
                "iac_generation_attempts": 1,
                }