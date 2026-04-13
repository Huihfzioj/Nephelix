import logging
import httpx
from typing import Optional, Dict
from backend.orchestrator.config import settings

logger = logging.getLogger(__name__)

OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_MODEL = "llama3.1:8b"


class PolicyGenerator:
    """
    Generates Rego policies from natural language descriptions using Ollama LLM.
    
    Integration points:
    - Takes policy description for Terraform security
    - Returns validated Rego code aligned with SecurityCompliance agent format
    - Policies are stored in MySQL + Azure Blob Storage for later use
    """

    def __init__(self):
        """Initialize the policy generator with Ollama LLM."""
        pass

    async def generate(
        self,
        description: str,
        provider: str,
        name: Optional[str] = None,
    ) -> Dict:
        """
        Generate Rego policy from description using Ollama.
        
        Args:
            description: Natural language policy description for Terraform
            provider: Cloud provider (aws, azure, gcp)
            name: Optional policy name
            
        Returns:
            Dict with:
            - name: Policy name
            - code: Generated Rego code (package nephelix format)
            - validation: Validation results
        """
        rego_code = await self._generate_rego(description, provider)
        if not rego_code:
            raise RuntimeError("Failed to generate Rego policy")
        
        validation = self._validate_rego(rego_code)
        
        return {
            "name": name or f"policy-{provider}",
            "code": rego_code,
            "validation": validation,
        }
    
    async def _generate_rego(self, description: str, provider: str) -> str | None:
        """
        Generate Rego policy using Ollama with Terraform-specific prompt.
        Aligned with SecurityCompliance agent's _generate_rego logic.
        """
        prompt = f"""You are an OPA Rego policy expert for Terraform security.

Generate a valid Rego policy for the following requirement:
"{description}"

Cloud provider: {provider}

CRITICAL — the input is a terraform plan JSON file with this structure:
input.configuration.root_module.resources  ← array of all resources

Each resource has:
resource.type   ← e.g. "aws_s3_bucket"
resource.name   ← e.g. "data"
resource.expressions.<attr>  ← attribute expressions from HCL

To check if a block is ABSENT use: not resource.expressions.<block_name>
To check a constant value use: resource.expressions.<attr>.constant_value == <value>

Rules:
- Package must be: package nephelix
- Violations go in deny set: deny[result] {{ ... }}
- result must have: rule_id, severity, resource, message, guideline
- Return ONLY Rego code, no markdown fences

Example — S3 bucket must have versioning enabled:
package nephelix

deny[result] {{
    resource := input.configuration.root_module.resources[_]
    resource.type == "aws_s3_bucket"
    not resource.expressions.versioning

    result := {{
        "rule_id":   "CUSTOM_S3_VERSIONING",
        "severity":  "HIGH",
        "resource":  resource.name,
        "message":   "S3 bucket does not have versioning enabled",
        "guideline": "Add versioning block with enabled = true",
    }}
}}

Example — RDS must not be publicly accessible:
package nephelix

deny[result] {{
    resource := input.configuration.root_module.resources[_]
    resource.type == "aws_db_instance"
    resource.expressions.publicly_accessible.constant_value == true

    result := {{
        "rule_id":   "CUSTOM_RDS_PUBLIC",
        "severity":  "HIGH",
        "resource":  resource.name,
        "message":   "RDS instance is publicly accessible",
        "guideline": "Set publicly_accessible = false",
    }}
}}

Now generate a policy for: "{description}"
Provider: {provider}
Return ONLY the Rego. Start with: package nephelix
"""
        try:
            response = httpx.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={
                    "model": OLLAMA_MODEL,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.0, "num_predict": 1024},
                },
                timeout=200,
            )
            response.raise_for_status()
            raw = response.json().get("response", "").strip()

            # Strip markdown fences if model added them
            if "```" in raw:
                lines = raw.splitlines()
                raw = "\n".join(
                    l for l in lines if not l.strip().startswith("```")
                )

            # Basic validation — must contain package declaration
            if "package nephelix" not in raw:
                logger.warning("[policy_generator] generated Rego missing package declaration")
                return None

            return raw.strip()

        except Exception as e:
            logger.error(f"[policy_generator] Ollama generation failed: {e}")
            return None
    
    def _validate_rego(self, code: str) -> Dict:
        """Validate Rego syntax (basic checks)."""
        errors = []
        if not code or "package nephelix" not in code:
            errors.append("Missing package nephelix declaration")
        if "deny" not in code:
            errors.append("No deny rules found")
        
        return {
            "valid": len(errors) == 0,
            "errors": errors,
        }
