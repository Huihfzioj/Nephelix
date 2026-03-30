from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, IaCOutput
from backend.orchestrator.agents.iac_generator.validators import TerraformValidationPipeline
from backend.shared.workspace import get_workspace
import logging
import httpx

logger = logging.getLogger(__name__)

OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_MODEL = "qwen2.5-coder:7b"

GENERATION_SYSTEM_PROMPT = """You are an expert Terraform engineer. 
Your task is to generate a complete, valid, production-ready Terraform script based on an architecture report.
 
Rules:
- Output ONLY raw HCL code. No markdown, no backticks, no explanations.
- The script must be a single self-contained main.tf file.
- All resource names must be valid Terraform identifiers.
- Follow Terraform best practices: use variables where appropriate, add descriptions to resources.
- Do not include provider configuration — it will be injected separately.
"""
 
FIX_SYSTEM_PROMPT = """You are an expert Terraform engineer tasked with fixing a broken Terraform script.
You will be given the original script and a list of validation errors.
 
Rules:
- Output ONLY the corrected raw HCL code. No markdown, no backticks, no explanations.
- Fix ONLY the reported errors. Do not restructure or rewrite unaffected parts.
- Preserve all resource names, logic, and structure that was not causing errors.
- Do not include provider configuration — it will be injected separately.
"""

def build_generation_prompt(architecture_report: Any, cloud_selection: Any, rag_section: str) -> str:
    provider = str(cloud_selection.recommended).lower() if cloud_selection else "aws"
    lines = [
        f"Target cloud provider: {provider}",
        "",
        "## Architecture Report",
        str(architecture_report),
    ]
    if rag_section:
        lines += ["", "## Relevant Terraform Examples (from knowledge base)", rag_section]
    lines += [
        "",
        "Generate a complete Terraform script (main.tf) for the architecture described above.",
    ]
    return "\n".join(lines)

def build_fix_prompt(terraform_script: str, validation_layer: str, validation_error: str) -> str:
    return (
        f"The following Terraform script failed validation at layer '{validation_layer}'.\n\n"
        f"## Validation Errors\n{validation_error}\n\n"
        f"## Original Script\n{terraform_script}\n\n"
        "Return the corrected script with the above errors fixed."
    )
 
async def call_llm(system_prompt: str, user_prompt: str) -> str:
    payload = {
        "model": OLLAMA_MODEL,
        "prompt": f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_prompt}",
        "stream": False,
        "options": {
            "temperature": 0.2,
            "num_predict": 4096,
        },
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(
            f"{OLLAMA_BASE_URL}/api/generate",
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
 
    text = data.get("response", "").strip()
    if not text:
        raise ValueError("Ollama returned an empty response")
 
    # Strip accidental markdown code fences
    if text.startswith("```"):
        lines = text.splitlines()
        # drop opening fence (```hcl / ```terraform / ```)
        lines = lines[1:]
        # drop closing fence if present
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
 
    return text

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
        
        generation_user_prompt = build_generation_prompt(
            architecture_report=state.architecture_report,
            cloud_selection=state.cloud_selection,
            rag_section=rag_section
        )
        terraform_script = ""
        last_error = ""
        last_layer = ""

        for attempt in range(1, self.max_generation_attempts + 1):
            is_fresh = attempt == 1 or not terraform_script

            logger.info(
                f"[iac_generator] attempt {attempt}/{self.max_generation_attempts}"
                + (
                    f" - correcting [{last_layer}]: {last_error[:80]}"
                    if last_error else " - fresh generation"
                )
            )    
            try:
                if is_fresh:
                    terraform_script = await call_llm(
                        system_prompt=GENERATION_SYSTEM_PROMPT,
                        user_prompt=generation_user_prompt
                    )
                else:
                    fix_prompt = build_fix_prompt(
                        terraform_script=terraform_script,
                        validation_layer=last_layer,
                        validation_error=last_error
                    )
                    terraform_script = await call_llm(
                        system_prompt=FIX_SYSTEM_PROMPT,
                        user_prompt=fix_prompt
                    )
            except Exception as e:
                last_error = f"LLM call failed: {e}"
                last_layer = "generation"
                logger.warning(f"[iac_generator] attempt {attempt} - {last_error}")
                terraform_script = ""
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