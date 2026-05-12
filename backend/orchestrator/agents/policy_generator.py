import logging
from typing import Optional, Dict

from groq import Groq, RateLimitError

from backend.shared.config import settings
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator

logger = logging.getLogger(__name__)

GROQ_MODEL = "llama-3.3-70b-versatile"

_PROMPT_TEMPLATE = """\
You are an OPA Rego policy expert for Terraform security.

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
- Return ONLY Rego code, no markdown fences, no explanation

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

Now generate a policy for: "{description}"
Provider: {provider}
Return ONLY the Rego. Start with: package nephelix
"""


class PolicyGenerator:
    """Generates Rego policies from natural language descriptions using Groq."""

    def __init__(self):
        api_keys = [
            k for k in [
                settings.GROQ_API_KEY_1,
                settings.GROQ_API_KEY_2,
                settings.GROQ_API_KEY_3,
            ] if k
        ]
        if not api_keys:
            raise RuntimeError(
                "No Groq API keys configured. "
                "Set GROQ_API_KEY_1 / _2 / _3 in .env"
            )
        self.rotator = GroqKeyRotator(keys=api_keys)

    async def generate(
        self,
        description: str,
        provider: str,
        name: Optional[str] = None,
    ) -> Dict:
        rego_code = await self._generate_rego(description, provider)
        if not rego_code:
            raise RuntimeError("Failed to generate Rego policy")

        return {
            "name": name or f"policy-{provider}",
            "code": rego_code,
            "validation": {"valid": True, "errors": []},
        }

    async def _generate_rego(self, description: str, provider: str) -> Optional[str]:
        prompt = _PROMPT_TEMPLATE.format(description=description, provider=provider)

        max_retries = len(self.rotator.keys)
        for attempt in range(max_retries):
            api_key = self.rotator.get_current_key()
            try:
                client = Groq(api_key=api_key)
                response = client.chat.completions.create(
                    model=GROQ_MODEL,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.0,
                    max_tokens=1024,
                )
                raw = (response.choices[0].message.content or "").strip()

                # Strip markdown fences if model added them
                if "```" in raw:
                    raw = "\n".join(
                        line for line in raw.splitlines()
                        if not line.strip().startswith("```")
                    )

                raw = raw.strip()

                if "package nephelix" not in raw:
                    logger.warning("[policy_generator] generated Rego missing package declaration")
                    return None

                logger.info("[policy_generator] Rego generated (%d chars)", len(raw))
                return raw

            except RateLimitError as exc:
                logger.warning(
                    "[policy_generator] rate limit on key %d: %s",
                    self.rotator.get_current_key_index(), exc,
                )
                self.rotator.mark_key_exhausted()
                next_key = self.rotator.get_next_available_key()
                if not next_key:
                    logger.error("[policy_generator] all Groq keys exhausted")
                    return None

            except Exception as exc:
                logger.error("[policy_generator] Groq call failed: %s", exc)
                return None

        return None
