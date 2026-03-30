from collections import defaultdict
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import IaCOutput, PipelineState, AuditReport
from backend.shared.workspace import get_workspace
from backend.orchestrator.config import settings
from backend.shared.finding_cache import get_finding_cache
from backend.security.input_safeguard import guard_custom_policy_request
import json
import logging
import os 
import shutil
import subprocess
import tempfile
from pathlib import Path
import httpx
import sys

logger = logging.getLogger(__name__)
# Add near other module-level constants
_PROVIDER_PIN_BLOCKS: dict[str, str] = {
    "aws": """
terraform {
  required_version = ">= 1.5.0, < 2.0.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}
""".strip()
}
_CHECKOV_PYTHON = (
    r"C:\checkov-env\Scripts\python.exe"
    if os.path.isfile(r"C:\checkov-env\Scripts\python.exe")
    else sys.executable   # fallback to main env
)

OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_MODEL    = "qwen2.5-coder:7b"
SERPER_API_KEY = settings.SERPER_API_KEY
SERPER_API_URL = "https://google.serper.dev/search"

ALWAYS_UNFIXABLE_RULE_PREFIXES = (
    "CVE-",    # actual CVEs — no code fix available
    "GHSA-",   # GitHub security advisories
)
_OPA_BINARY = os.environ.get("OPA_BIN") or (
    r"C:\opa\opa.exe" if os.path.isfile(r"C:\opa\opa.exe") else None
) or shutil.which("opa") or shutil.which("opa.exe")

#TODO : Resolve init timing out issues
#TODO : add in actual llm to detect security weaknesses

class SecurityAndComplianceAgent(BaseAgent):
    name = "security_compliance"
    description =  "Runs a multi-tool security and compliance audit on the generated IaC files. "
    required_state_keys = ["iac_output"]

    def __init__(self):
        try:
            result = subprocess.run(
                [_CHECKOV_PYTHON, "-m", "checkov.main", "--version"],
                capture_output=True, text=True, timeout=10,
            )
            self.checkov_available = result.returncode == 0
            if not self.checkov_available:
                logger.warning(
                    f"[iac_security] checkov not available "
                    f"(returncode={result.returncode}, "
                    f"stderr={result.stderr[:100]})"
                )
        except Exception as e:
            self.checkov_available = False
            logger.warning(f"[iac_security] checkov init error: {e}")
        self.trivy_available = shutil.which("trivy") is not None
        self.opa_bin = _OPA_BINARY
        self.opa_available = self.opa_bin is not None

        if not self.checkov_available:
            logger.warning("[iac_security] checkov not found")
        if not self.trivy_available:
            logger.warning("[iac_security] trivy not found")
        if not self.opa_available:
            logger.warning("[iac_security] opa not found")

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        iac = state.iac_output
        if not iac:
            raise ValueError("iac_output is None - cannot run security scan")
        
        provider = "aws"
        if state.cloud_selection:
            provider = str(state.cloud_selection.recommended.value).lower()

        workspace = get_workspace(state.run_id)
        tmp_dir = tempfile.mkdtemp(prefix="helexia_sec_")
        try:
            self.write_iac_files(iac, tmp_dir, provider)
            all_findings = []
            
            if self.checkov_available:
                checkov_findings = self.run_checkov(tmp_dir)
                all_findings.extend(checkov_findings)
                logger.info(f"[iac_security] checkov: {len(checkov_findings)} findings")
            else :
                logger.warning("[iac_security] skipping checkov - not installed")

            if iac.terraform_script:
                workspace_plan = workspace / "plan.json"
                if workspace_plan.exists() and workspace_plan.stat().st_size > 10:
                    shutil.copy2(str(workspace_plan), os.path.join(tmp_dir, "plan.json"))
                    logger.info("[iac_security] plan.json loaded from workspace")
                else:
                    logger.info("[iac_security] no plan.json in workspace - plan will be initialized now")
                    self.terraform_to_json(tmp_dir)
            else:
                logger.info("[iac_security] no terraform input - skipping terraform plan initialization")
            
            if self.trivy_available and iac.dockerfile:
                trivy_findings = self.run_trivy(tmp_dir)
                all_findings.extend(trivy_findings)
                logger.info(f"[iac_security] trivy: {len(trivy_findings)} findings")
            else :
                logger.info(f"[iac_security] skipping trivy")

            if self.opa_available and iac.terraform_script:
                opa_findings = self.run_opa_builtin(tmp_dir, provider, state.config.policy_profile)
                all_findings.extend(opa_findings)
                logger.info(f"[iac_security] opa built-in: {len(opa_findings)} findings")
            
            custom_policies = getattr(state.config, "custom_policies", [])
            if self.opa_available and custom_policies:
                findings = await self.run_opa_custom(
                    tmp_dir, custom_policies, provider
                )
                all_findings.extend(findings)
                logger.info(f"[iac_security] opa custom: {len(findings)} findings")
            if not self.opa_available:
                logger.info("[iac_security] skipping opa")

            classified_findings = await self.classify_findings(all_findings)
            report = self.build_report(classified_findings)
            logger.info(
                f"[iac_security] total={len(all_findings)}"
                f"fixable={len(report.fixable_findings)}"
                f"unfixable={len(report.unfixable_findings)}"
                f"critical={report.critical_count}"
                f"passed={report.compliance_passed}"
            )
            return {"audit_report": report}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def classify_findings(self, findings: list[dict]) -> list[dict]:
        classified = []
        grouped = defaultdict(list)
        for f in findings:
            key = f"{f.get("tool")}_{f.get("rule_id")}"
            grouped[key].append(f)

        cache = get_finding_cache()

        for key, group in grouped.items():
            sample = group[0]
            rule_id = sample.get("rule_id", "")

            if rule_id.startswith(ALWAYS_UNFIXABLE_RULE_PREFIXES):
                classification = self.cve_classification(rule_id)

            elif (cached := cache.get(key)) is not None:
                logger.info(f"[iac_security] Using cached result for classification")
                classification = cached

            else:
                classification = await self.get_classification(sample)
                cache.set(key, classification)

            for f in group:
                f.update(classification)
                classified.append(f)
        return classified
    
    async def get_classification(self, finding: dict) -> dict:
        search_results = await self.web_search(finding)
        prompt = self.build_prompt(finding, search_results)
        try:
            response = httpx.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={
                    "model": OLLAMA_MODEL,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.1, "num_predict": 500}
                },
                timeout=180
            )
            response.raise_for_status()
            result = response.json().get("response", "").strip()
            print(f"LLM result \n {result}")
            import re
            json_match = re.search(r'\{[^{}]*"fixable"[^{}]*\}', result, re.DOTALL)
            if json_match:
                classification = json.loads(json_match.group())
                if 'references' in classification:
                    # If references is a string, convert to list
                    if isinstance(classification['references'], str):
                        classification['references'] = [classification['references']]
                    # If references is a tuple, convert to list
                    elif isinstance(classification['references'], tuple):
                        classification['references'] = list(classification['references'])
                    # If it's None or empty, set to empty list
                    elif not classification['references']:
                        classification['references'] = []
                    # Ensure it's a list
                    elif not isinstance(classification['references'], list):
                        classification['references'] = [str(classification['references'])]
                else:
                    classification['references'] = []
                # Ensure all fields exist
                required = ['fixable', 'requires_human_intervention', 'fix_type', 
                           'fix_difficulty', 'fix_guidance', 'references']
                if all(field in classification for field in required):
                    return classification
            return self.fallback_classification(finding)
            
        except Exception as e:
            logger.error(f"[iac_security] LLM Classification failed: {e}")
            return self.fallback_classification(finding)
        
    async def web_search(self, finding: dict) -> str:
        if not SERPER_API_KEY:
            return ""
        rule_id = finding.get("rule_id", "")
        tool = finding.get("tool", "")
        message = finding.get("message", "")
        if rule_id.startswith(('CVE-', 'GHSA-')):
            query = f"{rule_id} vulnerability fix patch"
        elif tool == 'checkov':
            query = f"Checkov {rule_id} fix remediation"
        elif tool == 'trivy':
            query = f"Trivy {rule_id} fix solution"
        else:
            query = f"{rule_id} {message[:100]} fix"
        
        headers = {
            'X-API-KEY': SERPER_API_KEY,
            'Content-Type': 'application/json'
        }
        
        payload = {'q': query, 'num': 3}
        
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(SERPER_API_URL, headers=headers, json=payload)
                response.raise_for_status()
                results = response.json()
                
                # Format results as simple text
                formatted = []
                for r in results.get('organic', [])[:3]:
                    title = r.get('title', '')
                    snippet = r.get('snippet', '')
                    link = r.get('link', '')
                    formatted.append(f"• {title}\n  {snippet}\n  Source: {link}")
                
                # Add answer box if available
                if results.get('answerBox'):
                    answer = results.get('answerBox', {}).get('answer', '')
                    if answer:
                        formatted.insert(0, f"Quick Answer: {answer}")
                
                return "\n\n".join(formatted)
                
        except Exception as e:
            logger.error(f"[web_search] Error: {e}")
            return ""
        
    def build_prompt(self, finding: dict, search_results: str) -> str:
        prompt = f"""Classify this security finding:

        Tool: {finding.get('tool')}
        Rule ID: {finding.get('rule_id')}
        Severity: {finding.get('severity')}
        Message: {finding.get('message')}
        Resource: {finding.get('resource')}
        """
            
        if search_results:
            prompt += f"""
        Web Search Results:
        {search_results}

        Based on the search results, classify this finding.
        """
        else:
            prompt += """
        Classify this finding based on your knowledge.
        """
            
            prompt += """
        Return ONLY JSON with:
        {
            "fixable": true/false,
            "requires_human_intervention": true/false,
            "fix_type": "code_change|configuration_change|infrastructure_change|human_review|upstream_patch",
            "fix_difficulty": "easy|medium|hard",
            "fix_guidance": "specific steps to fix",
            "references": ["url1", "url2"]
        }

        IMPORTANT: references must be a JSON array of strings, even if empty or only one URL.
        Return ONLY valid JSON, no other text."""
    
        return prompt
    
    def cve_classification(self, rule_id: str) -> dict:
        """Static classification for CVEs"""
        return {
            'fixable': False,
            'requires_human_intervention': True,
            'fix_type': 'upstream_patch',
            'fix_difficulty': 'hard',
            'fix_guidance': f'Update to a version that addresses {rule_id}',
            'references': [f'https://nvd.nist.gov/vuln/detail/{rule_id}']
        }
    
    def fallback_classification(self, finding: dict) -> dict:
        """Simple fallback classification"""
        tool = finding.get('tool', '')
        
        if tool == 'checkov':
            return {
                'fixable': True,
                'requires_human_intervention': False,
                'fix_type': 'code_change',
                'fix_difficulty': 'medium',
                'fix_guidance': f'Modify IaC to comply with {finding.get("rule_id")}',
                'references': ['https://www.checkov.io/']
            }
        elif tool == 'trivy':
            return {
                'fixable': True,
                'requires_human_intervention': False,
                'fix_type': 'code_change',
                'fix_difficulty': 'medium',
                'fix_guidance': 'Update configuration to fix finding',
                'references': ['https://aquasecurity.github.io/trivy/']
            }
        else:
            return {
                'fixable': True,
                'requires_human_intervention': False,
                'fix_type': 'code_change',
                'fix_difficulty': 'medium',
                'fix_guidance': 'Review and fix security finding',
                'references': []
            }
        
        # Add inside SecurityAndComplianceAgent
    def ensure_provider_pinning(self, terraform_script: str, provider: str) -> str:
        """
        Ensure terraform required_providers pinning exists for selected cloud provider.
        If already pinned, keep script unchanged.
        """
        if not terraform_script or not terraform_script.strip():
            return terraform_script

        provider_key = (provider or "").strip().lower()
        block = _PROVIDER_PIN_BLOCKS.get(provider_key)
        if not block:
            return terraform_script

        script_lower = terraform_script.lower()

        # If user already has required_providers for this provider, do nothing.
        if "required_providers" in script_lower:
            if provider_key == "aws" and "aws" in script_lower:
                return terraform_script
            if provider_key == "azure" and "azurerm" in script_lower:
                return terraform_script
            if provider_key == "gcp" and "google" in script_lower:
                return terraform_script

        # Prepend pinned block
        return f"{block}\n\n{terraform_script.lstrip()}"

    def write_iac_files(self, iac: IaCOutput, tmp_dir: str, provider: str):
        root = Path(tmp_dir)
        if iac.dockerfile:
            (root / "Dockerfile").write_text(iac.dockerfile, encoding="utf-8")

        if iac.k8s_manifests:
            k8s_dir = root / "k8s"
            k8s_dir.mkdir(exist_ok=True)
            for filename, content in iac.k8s_manifests.items():
                (k8s_dir / filename).write_text(content, encoding="utf-8")

        if iac.helm_chart:
            helm_dir = root / "helm"
            helm_dir.mkdir(exist_ok=True)
            for filename, content in iac.helm_chart.items():
                path = helm_dir / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

        if iac.terraform_script:
            pinned_tf = self.ensure_provider_pinning(iac.terraform_script, provider)
            (root / "main.tf").write_text(pinned_tf, encoding="utf-8")

    def run_checkov(self, tmp_dir: str) -> list[dict]:
        try:
            result = subprocess.run(
                [
                    _CHECKOV_PYTHON, "-m", "checkov.main",
                    "--directory", tmp_dir,
                    "--output",    "json",
                    "--quiet",
                    "--compact",
                    "--skip-check", "CKV_GIT_1,CKV2_AWS_5",
                ],
                capture_output=True, text=True, timeout=120,
            )
            if not result.stdout.strip():
                return []
            
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                logger.error(f"[checkov] could not parse output: {result.stdout[:200]}")
                return []
            
            return self.parse_checkov_output(data, tmp_dir)
        
        except subprocess.TimeoutExpired:
            logger.error("[checkov] timed out after 120s")
            return []
        
        except Exception as e:
            logger.error(f"[checkov] error: {e}")
            return []
        
    def parse_checkov_output(self, data: dict | list, tmp_dir: str) -> list[dict]:
        findings = []
        if isinstance(data, list):
            for item in data:
                findings.extend(self.extract_checkov_failures(item, tmp_dir))
        elif isinstance(data, dict):
            findings.extend(self.extract_checkov_failures(data, tmp_dir))
        
        return findings
    
    def extract_checkov_failures(self, data: dict, tmp_dir: str) -> list[dict]:
        findings = []
        results = data.get("results", {})
        failed = results.get("failed_checks", [])

        for check in failed:
            rule_id = check.get("check_id", "")
            message = check.get("check_result", {}).get("result", "")
            resource = check.get("resource", "")
            file_abs = check.get("file_abs_path", "")
            severity = check.get("severity", "MEDIUM") or "MEDIUM"
            guideline = check.get("guideline", "")
            name = check.get("check", {})
            if isinstance(name, dict):
                name = name.get("name", "")
            try:
                file_rel = str(Path(file_abs).relative_to(tmp_dir))
            except ValueError:
                file_rel = file_abs

            findings.append({
                "tool": "checkov",
                "rule_id": rule_id,
                "severity": severity.upper(),
                "file": file_rel,
                "resource": resource,
                "message": name or message,
                "guideline": guideline
            })
        return findings
    
    def run_trivy(self, tmp_dir: str) -> list[dict]:
        dockerfile = os.path.join(tmp_dir, "Dockerfile")
        if not os.path.isfile(dockerfile):
            return []
        try:
            result = subprocess.run(
                ["trivy", "config", "--format", "json", "--quiet", dockerfile],
                capture_output=True, text=True, timeout=60,
            )
            if not result.stdout.strip():
                return []

            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                logger.error(f"[trivy] bad JSON: {result.stdout[:200]}")
                return []

            # Trivy can return a dict {"Results": [...]}
            # or a list directly [...] depending on version and flags
            if isinstance(data, list):
                findings = []
                for item in data:
                    if isinstance(item, dict):
                        findings.extend(self.parse_trivy(item))
                return findings

            if isinstance(data, dict):
                return self.parse_trivy(data)

            logger.warning(f"[trivy] unexpected output type: {type(data)}")
            return []

        except subprocess.TimeoutExpired:
            logger.error("[trivy] timed out after 60s")
            return []
        except Exception as e:
            logger.error(f"[trivy] error: {e}")
            return []


    def parse_trivy(self, data: dict) -> list[dict]:
        """
        Parse a single Trivy result dict.
        data must be a dict — list handling is done in _run_trivy.
        """
        if not isinstance(data, dict):
            logger.warning(f"[trivy] parse_trivy received non-dict: {type(data)}")
            return []

        findings = []

        # Top-level Results array
        results = data.get("Results", [])
        if not isinstance(results, list):
            return []

        for res in results:
            if not isinstance(res, dict):
                continue

            target = res.get("Target", "Dockerfile")

            for m in res.get("Misconfigurations") or []:
                if not isinstance(m, dict):
                    continue
                findings.append({
                    "tool":      "trivy",
                    "rule_id":   m.get("ID",         ""),
                    "severity":  (m.get("Severity") or "MEDIUM").upper(),
                    "file":      target,
                    "resource":  "",
                    "message":   m.get("Message",    ""),
                    "guideline": m.get("Resolution", ""),
                })

            for v in res.get("Vulnerabilities") or []:
                if not isinstance(v, dict):
                    continue
                sev = (v.get("Severity") or "UNKNOWN").upper()
                findings.append({
                    "tool":      "trivy",
                    "rule_id":   f"CVE-{v.get('VulnerabilityID', '')}",
                    "severity":  sev,
                    "file":      target,
                    "resource":  v.get("PkgName", ""),
                    "message": (
                        f"{v.get('VulnerabilityID', '')} in "
                        f"{v.get('PkgName', '')} {v.get('InstalledVersion', '')} — "
                        f"{v.get('Title', '')}"
                    ),
                    "guideline": f"Upgrade to {v.get('FixedVersion', 'patched version')}",
                })

        return findings
        
    def run_opa_builtin(self, tmp_dir: str, provider:str, policy_profile: str) -> list[dict]:
        policy_dir = self.get_policy_dir(provider, policy_profile)
        if not policy_dir  or not os.path.isdir(policy_dir):
            logger.info(f"[opa] no built in policies for provider={provider} profile={policy_profile}")
            return []
        return self._eval_opa(tmp_dir, policy_dir)
        
    def get_policy_dir(self, provider: str, profile: str) -> str | None:
        base = Path(__file__).parent / "policies"
        for p in [profile, "standard"]:
            d = base / provider / p
            if d.is_dir() and any(d.rglob("*.rego")):
                return str(d)
        global_dir = base / "global" / profile
        if global_dir.is_dir():
            return str(global_dir)
        return None
    
    async def run_opa_custom(self, tmp_dir: str, custom_policies: list[str], provider: str) -> list[dict]:
        all_findings = []
        custom_dir   = Path(tmp_dir) / "custom_policies"
        custom_dir.mkdir(exist_ok=True)

        for i, policy_description in enumerate(custom_policies):
            logger.info(f"[opa] generating custom policy: {policy_description[:60]}")

            safeguard_result = guard_custom_policy_request(policy_description)
            if safeguard_result.violation:
                logger.warning(f"[opa] BLOCKED custom policy generation due to safeguard \n CAUSE : {safeguard_result.rationale}")
                continue
            rego_code = await self._generate_rego(policy_description, provider)
            if not rego_code:
                logger.warning(f"[opa] LLM failed to generate policy for: {policy_description}")
                continue

            policy_file = custom_dir / f"custom_policy_{i}.rego"
            policy_file.write_text(rego_code, encoding="utf-8")
            if rego_code:
                print(f"[DEBUG] Generated Rego:\n{rego_code}")
            logger.info(f"[opa] wrote custom policy to {policy_file}")

            findings = self._eval_opa(tmp_dir, str(custom_dir))
            for f in findings:
                f["custom_policy_description"] = policy_description
            all_findings.extend(findings)

        return all_findings
    
    async def _generate_rego(self, description: str, provider: str) -> str | None:
        #TODO : change prompt and improve policy generation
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
        - Package must be: package helexia
        - Violations go in deny set: deny[result] {{ ... }}
        - result must have: rule_id, severity, resource, message, guideline
        - Return ONLY Rego code, no markdown fences

        Example — S3 bucket must have versioning enabled:
        package helexia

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
        package helexia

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
        Return ONLY the Rego. Start with: package helexia
        """
        try:
            response = httpx.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={
                    "model":  OLLAMA_MODEL,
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
                raw   = "\n".join(
                    l for l in lines if not l.strip().startswith("```")
                )

            # Basic validation — must contain package declaration
            if "package helexia" not in raw:
                logger.warning("[opa] generated Rego missing package declaration")
                return None

            return raw.strip()

        except Exception as e:
            logger.error(f"[opa] LLM generation failed: {e}")
            return None
    
    def _eval_opa(self, tmp_dir: str, policy_dir: str) -> list[dict]:
        terraform_file = os.path.join(tmp_dir, "main.tf")
        if not os.path.isfile(terraform_file):
            return []
        
        json_file = self.terraform_to_json(tmp_dir)
        if not json_file:
            logger.warning("[opa] terraform JSON conversion failed - skipping OPA")
            return []
        
        try:
            result = subprocess.run(
                [
                    self.opa_bin, "eval",
                    self.detect_rego_version(policy_dir),
                    "--data",   policy_dir,
                    "--input",  json_file,
                    "--format", "json",
                    "data.helexia.deny",
                ],
                capture_output=True, text=True, timeout=30,
            )

            if result.stderr.strip():
                logger.debug(f"[opa] stderr: {result.stderr.strip()[:200]}")
            if not result.stdout.strip():
                return []

            data       = json.loads(result.stdout)
            violations = []
            for res in data.get("result", []):
                for expr in res.get("expressions", []):
                    value = expr.get("value", [])
                    if isinstance(value, list):
                        for v in value:
                            violations.append({
                                "tool":     "opa",
                                "rule_id":  v.get("rule_id",  "CUSTOM_POLICY"),
                                "severity": v.get("severity", "HIGH").upper(),
                                "file":     "main.tf",
                                "resource": v.get("resource", ""),
                                "message":  v.get("message",  "Policy violation"),
                                "guideline":v.get("guideline",""),
                            })
            return violations

        except subprocess.TimeoutExpired:
            logger.error("[opa] timed out")
            return []
        except Exception as e:
            logger.error(f"[opa] error: {e}")
            return []
    
    def terraform_to_json(self, tmp_dir: str) -> str | None:
        terraform_bin = shutil.which("terraform")
        if not terraform_bin:
            logger.warning("[opa] terraform not found — cannot convert to JSON")
            return None
        
        json_path = os.path.join(tmp_dir, "plan.json")
        env = os.environ.copy()
        env = os.environ.copy()
        env["AWS_ACCESS_KEY_ID"]         = env.get("AWS_ACCESS_KEY_ID",     "test")
        env["AWS_SECRET_ACCESS_KEY"]     = env.get("AWS_SECRET_ACCESS_KEY", "test")
        env["AWS_DEFAULT_REGION"]        = env.get("AWS_DEFAULT_REGION",    "us-east-1")
        env["AWS_EC2_METADATA_DISABLED"] = "true"
        plugin_cache_dir = os.path.join(
            os.path.expanduser("~"), ".terraform.d", "plugin-cache"
        )

        plugin_cache_dir = os.path.normpath(plugin_cache_dir).replace("\\", "/")
        os.makedirs(plugin_cache_dir, exist_ok=True)

        env["TF_PLUGIN_CACHE_DIR"] = plugin_cache_dir

        try:
            if not os.path.exists(os.path.join(tmp_dir, ".terraform")):
                r = subprocess.run(
                ["terraform", "init", "-backend=false", "-no-color", "-input=false"],
                cwd=tmp_dir, capture_output=True, text=True,
                timeout=200, env=env,
                )
                if r.returncode != 0:
                    logger.warning(f"[opa] terraform init failed: {r.stderr[:100]}")
                    return None
                
            r = subprocess.run(
             [
                "terraform", "plan",
                "-out=plan.out",
                "-no-color",
                "-input=false",
                "-detailed-exitcode",
                "-lock=false",
                "-refresh=false",
            ],
            cwd=tmp_dir, capture_output=True, text=True,
            timeout=180, env=env,
            )
            if r.returncode not in (0, 2):
                logger.warning(f"[opa] terraform plan failed: {r.stderr[:300]}")
                return None
            plan_path = os.path.join(tmp_dir, "plan.out")
            if not os.path.isfile(plan_path):
                logger.warning("[opa] plan.out missing after terraform plan")
                return None
            with open(os.path.join(tmp_dir, "plan.json"), "w", encoding="utf-8") as f:
                show = subprocess.run(
                    ["terraform", "show", "-json", "plan.out"],
                    cwd=tmp_dir,
                    stdout=f,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=60,
                    env=env,
                )
            if show.returncode != 0:
                logger.warning(f"[opa] terraform show failed: {show.stderr[:300]}")
                return None
            if os.path.isfile(json_path) and os.path.getsize(json_path) > 10:
                return json_path

            return None
        except Exception as e:
            logger.error(f"[opa] terraform to JSON failed: {e}")
            return None
    
    def detect_rego_version(self, policy_dir: str) -> str:
        for rego_file in Path(policy_dir).rglob("*.rego"):
            try:
                content = rego_file.read_text(encoding="utf-8", errors="ignore")
                if "import rego.v1" in content:
                    return "--v1-compatible"
            except Exception:
                continue
        return "--v0-compatible"
    
    def build_report(self, findings: list[dict]) -> AuditReport:
        fixable = [f for f in findings if f.get('fixable', True)]
        unfixable = [f for f in findings if not f.get('fixable', True)]

        critical_count = sum(
            1 for f in findings if f.get("severity") == "CRITICAL"
        )
        high_count = sum(
            1 for f in findings if f.get("severity") == "HIGH"
        )

        # Pipeline is blocked only by unfixable findings
        # Fixable findings trigger regeneration, not blocking
        compliance_passed = len(unfixable) == 0

        return AuditReport(
            compliance_passed  = compliance_passed,
            critical_count     = critical_count,
            high_count         = high_count,
            fixable_findings   = fixable,
            unfixable_findings = unfixable,
        )