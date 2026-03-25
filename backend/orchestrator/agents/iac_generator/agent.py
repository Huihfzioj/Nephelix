from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, IaCOutput
from backend.orchestrator.agents.iac_generator.validators import TerraformValidationPipeline
from backend.shared.workspace import get_workspace
import logging

logger = logging.getLogger(__name__)

OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_MODEL = "qwen2.5-coder:7b"

#TODO : change the model into the optimal one and benchmark rag performance
class IacGeneratorAgent(BaseAgent):
    name = "iac_generator"
    description = "Generates the required IaC files"
    required_state_keys = ["architecture_report"]
    max_generation_attempts = 3
    
    def __init__(self):
        self.validator = TerraformValidationPipeline()
        try:
            from backend.orchestrator.agents.iac_generator.rag import NaiveRAGRetriever
            self.rag = NaiveRAGRetriever()
            logger.info("[iac_generator] RAG retriever loaded")
        except Exception as e:
            self.rag = None 
            logger.warning(f"[iac_generator] RAG unavailable: {e}")

    async def _execute(self, state: PipelineState) -> dict[str, Any]: 
        provider = "aws"
        if state.cloud_selection:
            provider = str(state.cloud_selection.recommended).lower()
        rag_section = ""
        if self.rag:
            try:
                context = self.rag.retrieve(
                    architecture=state.architecture_report,
                    cloud=state.cloud_selection
                )
                rag_section = self.rag.format_for_prompt(context)
                logger.info(
                    f"[iac_generator] RAG : {len(context.resources)} resources, {len(context.modules)} modules"
                )
            except Exception as e:
                logger.warning(f"[iac_generator] RAG retrieval failed: {e}")
        last_error = ""
        last_layer = ""

        for attempt in range(1, self.max_generation_attempts + 1):
            logger.info(
                f"[iac_generator] attempt {attempt}/{self.max_generation_attempts}"
                + (
                    f" - correcting [{last_layer}]: {last_error[:80]}"
                    if last_error else " - fresh generation"
                )
            )    
            # TODO : real LLM call here
            terraform_script = ""

            if not terraform_script:
                last_error = "LLM returned an empty response"
                last_layer = "generation"
                logger.warning(f"[iac_generator] attempt {attempt} — empty LLM response")
                continue

            workspace = get_workspace(state.run_id)
            validation = self.validator.validate(terraform_script, provider, workspace)
            if not validation.passed:
                logger.warning(
                    f"[iac_generator] attempt {attempt} failed "
                    f"[{validation.layer}]: {validation.error[:100]}"
                )
                last_error = validation.error
                last_layer = validation.layer
                continue

            logger.info(
                f"[iac_generator] validation passed on attempt {attempt} "
                f"(layer reached: {validation.layer})"
            )
            return {
                "iac_output": IaCOutput(
                    terraform_script  = terraform_script,
                    validation_passed = True,
                ),
                "iac_generation_attempts": attempt,
                "iac_exhausted":           False,
            }
        logger.error(
            f"[iac_generator] exhausted {self.max_generation_attempts} attempts. "
            f"Last failure [{last_layer}]: {last_error[:120]}"
        )
        return {
            "iac_output":              None,
            "iac_generation_attempts": self.max_generation_attempts,
            "iac_exhausted":           True,
            "error": (
                f"Terraform generation failed after "
                f"{self.max_generation_attempts} attempts. "
                f"Last failure — [{last_layer}]: {last_error}"
            ),
        }