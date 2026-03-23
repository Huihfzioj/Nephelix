from typing import Any 
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import IaCOutput, PipelineState, AuditReport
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

_CHECKOV_PYTHON = (
    r"C:\checkov-env\Scripts\python.exe"
    if os.path.isfile(r"C:\checkov-env\Scripts\python.exe")
    else sys.executable   # fallback to main env
)

OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_MODEL    = "qwen2.5-coder:7b"

#---------Checkov rule classification---------
FIXABLE_RULE_IDS = {
    # Dockerfile
    "CKV_DOCKER_2",   # no HEALTHCHECK
    "CKV_DOCKER_3",   # no USER defined — runs as root
    "CKV_DOCKER_7",   # using latest tag
    "CKV_DOCKER_8",   # sudo used in RUN
    # Kubernetes
    "CKV_K8S_6",      # no readOnlyRootFilesystem
    "CKV_K8S_8",      # no liveness probe
    "CKV_K8S_9",      # no readiness probe
    "CKV_K8S_10",     # no CPU limits
    "CKV_K8S_11",     # no CPU requests
    "CKV_K8S_12",     # no memory limits
    "CKV_K8S_13",     # no memory requests
    "CKV_K8S_14",     # no security context
    "CKV_K8S_15",     # image pull policy not Always
    "CKV_K8S_20",     # privileged container
    "CKV_K8S_21",     # default namespace
    "CKV_K8S_28",     # allowPrivilegeEscalation not false
    "CKV_K8S_30",     # no drop ALL capabilities
    "CKV_K8S_35",     # no secrets as env vars
    "CKV_K8S_43",     # image uses digest not tag
    # Terraform AWS
    "CKV_AWS_3",      # S3 logging not enabled
    "CKV_AWS_18",     # S3 access logging
    "CKV_AWS_19",     # S3 encryption not enabled
    "CKV_AWS_20",     # S3 bucket public
    "CKV_AWS_21",     # S3 versioning not enabled
    "CKV_AWS_53",     # S3 block public ACLs
    "CKV_AWS_54",     # S3 block public policy
    "CKV_AWS_55",     # S3 ignore public ACLs
    "CKV_AWS_56",     # S3 restrict public buckets
    "CKV_AWS_23",     # RDS encryption not enabled
    "CKV_AWS_16",     # RDS no multi-AZ
    "CKV_AWS_17",     # RDS publicly accessible
    "CKV_AWS_118",    # RDS no deletion protection
    # Terraform GCP
    "CKV_GCP_1",      # GCS bucket not uniform access
    "CKV_GCP_14",     # SQL no backup
    "CKV_GCP_15",     # SQL public IP
    "CKV_GCP_17",     # GKE no private endpoint
    # Terraform Azure
    "CKV_AZURE_1",    # storage HTTPS not enforced
    "CKV_AZURE_3",    # storage public access
    "CKV_AZURE_35",   # storage min TLS
    "CKV_AZURE_13",   # AKS RBAC not enabled
}

ALWAYS_UNFIXABLE_RULE_PREFIXES = (
    "CVE-",    # actual CVEs — no code fix available
    "GHSA-",   # GitHub security advisories
)
HUMAN_SIGNOFF_RULES = {
    "CUSTOM_COMPLIANCE_GDPR",
    "CUSTOM_COMPLIANCE_HIPAA",
    "CUSTOM_COMPLIANCE_SOC2",
    "CUSTOM_MFA_REQUIRED",
    # CKV2 rules requiring account-level org changes
    "CKV2_AWS_5",    # Security Hub not enabled (account-level)
    "CKV2_AWS_18",   # CloudTrail not enabled (account-level)
    "CKV2_AWS_38",   # S3 account-level public access block (account-level)
    "CKV2_AZURE_47", # Microsoft Defender for servers (subscription-level)
}
_OPA_BINARY = os.environ.get("OPA_BIN") or (
    r"C:\opa\opa.exe" if os.path.isfile(r"C:\opa\opa.exe") else None
) or shutil.which("opa") or shutil.which("opa.exe")

#TODO : Add in automatic classification of vulnerabilities (fixable / unfixable) using simple web search
class SecurityAndComplianceAgent(BaseAgent):
    name = "security_compliance"
    description =  "Runs a multi-tool security and compliance audit on the generated IaC files. "
    required_state_keys = ["iac_output"]

    def __init__(self):
        result = subprocess.run(
            [r"C:\checkov-env\Scripts\python.exe", "-m", "checkov.main", "--version"],
            capture_output=True, text=True
        )
        print("returncode:", result.returncode)
        print("stdout:", result.stdout)
        print("stderr:", result.stderr[:500])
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
            provider = str(state.cloud_selection.recommended).lower()

        tmp_dir = tempfile.mkdtemp(prefix="helexia_sec_")
        try:
            self.write_iac_files(iac, tmp_dir)
            all_findings = []
            
            if self.checkov_available:
                checkov_findings = self.run_checkov(tmp_dir)
                all_findings.extend(checkov_findings)
                logger.info(f"[iac_security] checkov: {len(checkov_findings)} findings")
            else :
                logger.warning("[iac_security] skipping checkov - not installed")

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

            report = self.build_report(all_findings)
            logger.info(
                f"[iac_security] total={len(all_findings)}"
                f"fixable={len(report.fixable_findings)}"
                f"unfixable={len(report.unfixable_findings)}"
                f"critical={report.critical_count}"
                f"passed={report.compliance_passed}"
            )
            return {"iac_security_report": report}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def write_iac_files(self, iac: IaCOutput, tmp_dir: str):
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
            (root / "main.tf").write_text(iac.terraform_script, encoding="utf-8")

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
        return self.eval_opa(tmp_dir, policy_dir)
        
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
        #TODO : change prompt and improve policy genertion
        prompt = f"""You are an OPA Rego policy expert for Terraform security.

Generate a valid Rego policy for the following requirement:
"{description}"

Cloud provider: {provider}

IMPORTANT — the input structure for Terraform HCL is:
input.resource.<resource_type>.<resource_name>

Examples for {provider}:
  input.resource.aws_s3_bucket[name]
  input.resource.aws_security_group[name]
  input.resource.aws_db_instance[name]
  input.resource.google_storage_bucket[name]
  input.resource.azurerm_storage_account[name]

Do NOT use input.resource.cloudprovider or any nested provider key.
The resource type is used directly as the key.

Rules:
- Package must be: package helexia
- Violations must be added to the `deny` set
- Each violation must be an object with: rule_id, severity, resource, message, guideline
- Use future.keywords.in
- Return ONLY the Rego code, no explanation, no markdown fences

Example for "S3 buckets must have versioning enabled":
package helexia

import future.keywords.in

deny[result] {{
    resource := input.resource.aws_s3_bucket[name]
    not resource.versioning[_].enabled

    result := {{
        "rule_id":   "CUSTOM_S3_VERSIONING",
        "severity":  "HIGH",
        "resource":  name,
        "message":   "S3 bucket does not have versioning enabled",
        "guideline": "Add versioning block with enabled = true",
    }}
}}
"""
        try:
            response = httpx.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={
                    "model":  OLLAMA_MODEL,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.1, "num_predict": 1024},
                },
                timeout=180,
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

        try:
            result = subprocess.run(
                [
                    self.opa_bin, "eval",
                    "--data",   policy_dir,
                    "--input",  terraform_file,
                    "--format", "json",
                    "data.agitops.deny",
                ],
                capture_output=True, text=True, timeout=30,
            )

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
        
    def is_fixable(self, finding: dict) -> bool:

        rule_id  = finding.get("rule_id", "")
        tool     = finding.get("tool",    "")

        # CVEs — no code fix, need upstream patch
        for prefix in ALWAYS_UNFIXABLE_RULE_PREFIXES:
            if rule_id.startswith(prefix):
                return False

        # Custom OPA rules requiring human sign-off
        if rule_id in HUMAN_SIGNOFF_RULES:
            return False

        # ── Always fixable ────────────────────────────────────────────────────

        if rule_id in FIXABLE_RULE_IDS:
            return True

        # ── Tool-based heuristics for unknown rules ───────────────────────────

        # Checkov misconfigurations are generally fixable code changes
        if tool == "checkov":
            return True

        # Trivy misconfigurations (not CVEs) are fixable
        if tool == "trivy" and "CVE" not in rule_id:
            return True

        # OPA custom violations — fixable unless human sign-off required
        if tool == "opa":
            return True

        return False
    
    def build_report(self, findings: list[dict]) -> AuditReport:
        fixable   = [f for f in findings if self.is_fixable(f)]
        unfixable = [f for f in findings if not self.is_fixable(f)]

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