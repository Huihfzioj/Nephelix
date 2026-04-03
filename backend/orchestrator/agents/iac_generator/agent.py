from typing import Any
import asyncio
from langchain.messages import HumanMessage, SystemMessage
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, IaCOutput
from backend.orchestrator.agents.iac_generator.validators import TerraformValidationPipeline
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator
from backend.shared.workspace import get_workspace
from backend.shared.config import settings
from langchain_groq import ChatGroq
import logging

logger = logging.getLogger(__name__)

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
 
async def call_llm(llm: ChatGroq, system_prompt: str, user_prompt: str) -> str:
    """Call Groq LLM with system and user prompts."""
    
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt)
    ]
    
    # Run LLM call in thread pool since it's not truly async
    response = await asyncio.to_thread(llm.invoke, messages)
    text = response.content.strip()
    
    if not text:
        raise ValueError("Groq returned an empty response")
    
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

class IacGeneratorAgent(BaseAgent):
    name = "iac_generator"
    description = "Generates the required IaC files"
    required_state_keys = ["architecture_report"]
    max_generation_attempts = 3
    
    def build_llm(self):
        """Build LLM with current active Groq key."""
        current_key = self.groq_rotator.get_current_key()
        return ChatGroq(
            api_key=current_key,
            model="llama-3.3-70b-versatile",
            temperature=0.2,
        )
    
    def __init__(self):
        self.validator = TerraformValidationPipeline()
        
        # Initialize Groq key rotator
        api_keys = [
            settings.GROQ_API_KEY_1,
            settings.GROQ_API_KEY_2,
            settings.GROQ_API_KEY_3,
        ]
        api_keys = [key for key in api_keys if key]
        
        if not api_keys:
            raise ValueError("No Groq API keys configured in settings")
        
        self.groq_rotator = GroqKeyRotator(keys=api_keys)
        
        try:
            from backend.orchestrator.agents.iac_generator.rag import NaiveRAGRetriever
            self.rag = NaiveRAGRetriever()
            logger.info("[iac_generator] RAG retriever loaded")
        except Exception as e:
            self.rag = None 
            logger.warning(f"[iac_generator] RAG unavailable: {e}")

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        max_retries = len(self.groq_rotator.keys)
        retry_count = 0
        
        while retry_count < max_retries:
            try:
                return await self._try_generate(state)
            except Exception as exc:
                if self.groq_rotator.is_rate_limit_error(exc):
                    self.groq_rotator.mark_key_exhausted()
                    next_key = self.groq_rotator.get_next_available_key()
                    
                    if next_key:
                        logger.warning(
                            f"[iac_generator] rate limit hit, rotating to next key "
                            f"({self.groq_rotator.get_current_key_index() + 1}/"
                            f"{len(self.groq_rotator.keys)})"
                        )
                        retry_count += 1
                        continue
                    else:
                        logger.error("[iac_generator] all Groq API keys exhausted!")
                        raise RuntimeError("All Groq API keys are rate-limited")
                else:
                    # Not a rate limit error, propagate immediately
                    raise
    
    async def _try_generate(self, state: PipelineState) -> dict[str, Any]:
        """Attempt generation with current Groq key."""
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
            llm = self.build_llm()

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
                        llm=llm,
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
                        llm=llm,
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