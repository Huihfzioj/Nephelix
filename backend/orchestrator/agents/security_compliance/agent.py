from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import IaCOutput, PipelineState
from backend.shared.workspace import get_workspace
from backend.shared.finding_classifier import build_audit_report
from backend.security.input_safeguard import guard_custom_policy_request
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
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
        # NOTE: checkov 3.x has a heavy import tree — a cold first run (with
        # Windows Defender scanning the dependency wheels) can take well over
        # 10s. A too-tight probe timeout here used to silently and PERMANENTLY
        # disable checkov for the life of the server process. We use a generous
        # timeout and, in `_execute`, lazily re-probe if this cold check failed.
        self.checkov_available = self._probe_checkov(timeout=60)
        self.trivy_available = shutil.which("trivy") is not None
        self.opa_bin = _OPA_BINARY
        self.opa_available = self.opa_bin is not None

        if not self.checkov_available:
            logger.warning("[iac_security] checkov not found")
        if not self.trivy_available:
            logger.warning("[iac_security] trivy not found")
        if not self.opa_available:
            logger.warning("[iac_security] opa not found")

    def _probe_checkov(self, timeout: int = 60) -> bool:
        """Return True if checkov can run. Resilient to the heavy/slow cold
        import: a TimeoutExpired here means 'too slow to confirm now', not
        'broken' — but we still report it so a genuinely-missing checkov is
        visible in the logs."""
        try:
            result = subprocess.run(
                [_CHECKOV_PYTHON, "-m", "checkov.main", "--version"],
                capture_output=True, text=True, timeout=timeout,
            )
            ok = result.returncode == 0
            if not ok:
                logger.warning(
                    f"[iac_security] checkov probe failed "
                    f"(python={_CHECKOV_PYTHON}, returncode={result.returncode}, "
                    f"stderr={result.stderr[:200]})"
                )
            return ok
        except subprocess.TimeoutExpired:
            logger.warning(
                f"[iac_security] checkov --version probe timed out after {timeout}s "
                f"(python={_CHECKOV_PYTHON}) — will retry lazily at scan time"
            )
            return False
        except Exception as e:
            logger.warning(f"[iac_security] checkov probe error: {e}")
            return False

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        iac = state.iac_output
        if not iac:
            raise ValueError("iac_output is None - cannot run security scan")
        
        provider = "aws"
        if state.cloud_selection:
            provider = str(state.cloud_selection.recommended.value).lower()

        workspace = get_workspace(state.run_id)
        tmp_dir = tempfile.mkdtemp(prefix="nephelix_sec_")
        # Scanner unavailability is surfaced to the wizard (Step 5) so a
        # "0 findings" result driven by a missing scanner doesn't read as
        # "clean IaC". Populated below, attached to the report at the end.
        scanner_warnings: list[str] = []
        try:
            self.write_iac_files(iac, tmp_dir, provider)
            all_findings = []

            # Lazily re-probe checkov: the cold-start import may have been too
            # slow at server boot (permanently disabling it); by scan time the
            # OS file cache is warm, so retry once before giving up.
            if not self.checkov_available:
                logger.info("[iac_security] checkov was unavailable — re-probing")
                self.checkov_available = self._probe_checkov(timeout=90)

            if self.checkov_available:
                checkov_findings = self.run_checkov(tmp_dir)
                all_findings.extend(checkov_findings)
                logger.info(f"[iac_security] checkov: {len(checkov_findings)} findings")
            else :
                logger.warning("[iac_security] skipping checkov - not available")
                scanner_warnings.append(
                    "Checkov (IaC misconfiguration scanner) was unavailable — "
                    "Terraform/Kubernetes/Dockerfile misconfig results are incomplete."
                )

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
            
            if self.trivy_available and (iac.dockerfiles or iac.dockerfile):
                trivy_findings = self.run_trivy(tmp_dir)
                all_findings.extend(trivy_findings)
                logger.info(f"[iac_security] trivy: {len(trivy_findings)} findings")
            elif (iac.dockerfiles or iac.dockerfile) and not self.trivy_available:
                logger.warning("[iac_security] skipping trivy - not available")
                scanner_warnings.append(
                    "Trivy (container image scanner) was unavailable — "
                    "Dockerfile vulnerability/misconfig results are incomplete."
                )
            else :
                logger.info(f"[iac_security] skipping trivy")

            if self.opa_available and iac.terraform_script:
                opa_findings = self.run_opa_builtin(tmp_dir, provider)
                all_findings.extend(opa_findings)
                logger.info(f"[iac_security] opa built-in: {len(opa_findings)} findings")
            
            # Load and evaluate the org's custom OPA policies the user selected
            # for this run (config.custom_policies). Scoped to the run's org so
            # one org can't pull another's policies.
            if self.opa_available and iac.terraform_script:
                org_id   = (getattr(state, "org_id", "") or "").strip()
                selected = list(getattr(state.config, "custom_policies", []) or [])
                if org_id:
                    findings = await self.run_opa_custom(tmp_dir, org_id, provider, selected)
                    all_findings.extend(findings)
                    logger.info(f"[iac_security] opa custom: {len(findings)} findings")
                else:
                    logger.info("[iac_security] no org_id on run — skipping custom OPA policies")
            if not self.opa_available:
                logger.info("[iac_security] skipping opa")

            # Categorize + build the report through the SHARED classifier so
            # this agent and the source_security_scan agent agree on what
            # "fixable" means and on the compliance gate.
            report = build_audit_report(all_findings)
            if scanner_warnings:
                report.scanner_warnings = list(scanner_warnings)
            # Advance the security-loop counter so should_continue_after_iac_security
            # eventually stops retrying (bounded regeneration, not infinite).
            retries = int(getattr(state, "iac_security_retries", 0) or 0) + 1
            logger.info(
                f"[iac_security] pass {retries} — total={len(all_findings)} "
                f"fixable={len(report.fixable_findings)} "
                f"unfixable={len(report.unfixable_findings)} "
                f"critical={report.critical_count} "
                f"passed={report.compliance_passed} "
                f"warnings={len(scanner_warnings)}"
            )
            return {"audit_report": report, "iac_security_retries": retries}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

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
        # Per-service Dockerfiles → dockerfiles/<service>/Dockerfile so
        # trivy's filesystem scan picks up every image.  Fall back to
        # the single `dockerfile` for older single-image output.
        if iac.dockerfiles:
            for _svc, _content in iac.dockerfiles.items():
                _safe = "".join(c if (c.isalnum() or c in "-_") else "-"
                                for c in str(_svc)) or "service"
                _d = root / "dockerfiles" / _safe
                _d.mkdir(parents=True, exist_ok=True)
                (_d / "Dockerfile").write_text(_content, encoding="utf-8")
        elif iac.dockerfile:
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
                    # NOT --compact: we want code_block (the offending HCL) in
                    # the output so findings show what/where, not just the id.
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
            # `check_name` is the human description (what's wrong). The old code
            # read `check.get("check")` (a non-existent key) → empty title, and
            # used `check_result.result` (literally "FAILED") as the message.
            name = (check.get("check_name") or "").strip()
            resource = check.get("resource", "")
            file_abs = check.get("file_abs_path", "") or check.get("file_path", "")
            severity = (check.get("severity") or "MEDIUM") or "MEDIUM"
            guideline = check.get("guideline", "") or ""
            # WHERE: file_line_range = [start, end].
            rng = check.get("file_line_range") or []
            line = int(rng[0]) if rng else 0
            # The offending HCL (code_block = [[lineno, "code"], …]); present
            # only when checkov isn't run with --compact.
            code_block = check.get("code_block") or []
            code = "\n".join(
                str(c[1]).rstrip("\n")
                for c in code_block if isinstance(c, (list, tuple)) and len(c) >= 2
            )[:2000]
            try:
                file_rel = str(Path(file_abs).relative_to(tmp_dir))
            except (ValueError, TypeError):
                file_rel = file_abs or ""

            # Canonical finding schema — see backend/shared/finding_classifier.py.
            findings.append({
                "tool": "checkov",
                "type": "MISCONFIG",
                "rule_id": rule_id,
                "severity": severity.upper(),
                "title": name or rule_id,
                "message": name or rule_id,
                "file": file_rel,
                "line": line,
                "resource": resource,
                "version": "",
                "fixed_version": "",
                "code": code,
                "guideline": guideline,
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

            # Canonical finding schema — see backend/shared/finding_classifier.py.
            for m in res.get("Misconfigurations") or []:
                if not isinstance(m, dict):
                    continue
                findings.append({
                    "tool":          "trivy",
                    "type":          "MISCONFIG",
                    "rule_id":       m.get("ID", ""),
                    "severity":      (m.get("Severity") or "MEDIUM").upper(),
                    "title":         m.get("Title", "") or m.get("ID", ""),
                    "message":       m.get("Message", ""),
                    "file":          target,
                    "line":          0,
                    "resource":      "",
                    "version":       "",
                    "fixed_version": "",
                    "code":          "",
                    "guideline":     m.get("Resolution", ""),
                })

            for v in res.get("Vulnerabilities") or []:
                if not isinstance(v, dict):
                    continue
                # VulnerabilityID is already a CVE-…/GHSA-… id — use it as
                # rule_id verbatim (the old f"CVE-{id}" double-prefixed it).
                vuln_id = v.get("VulnerabilityID", "")
                fixed = v.get("FixedVersion", "")
                findings.append({
                    "tool":          "trivy",
                    "type":          "CVE",
                    "rule_id":       vuln_id,
                    "severity":      (v.get("Severity") or "UNKNOWN").upper(),
                    "title":         v.get("Title", "") or vuln_id,
                    "message": (
                        f"{vuln_id} in {v.get('PkgName', '')} "
                        f"{v.get('InstalledVersion', '')} — {v.get('Title', '')}"
                    ),
                    "file":          target,
                    "line":          0,
                    "resource":      v.get("PkgName", ""),
                    "version":       v.get("InstalledVersion", ""),
                    "fixed_version": fixed,
                    "code":          "",
                    "guideline": (
                        f"Upgrade to {fixed}" if fixed
                        else "No fixed version published."
                    ),
                })

        return findings
        
    def run_opa_builtin(self, tmp_dir: str, provider: str) -> list[dict]:
        policy_dir = self.get_policy_dir(provider)
        if not policy_dir or not os.path.isdir(policy_dir):
            logger.info(f"[opa] no built-in policies for provider={provider}")
            return []
        return self._eval_opa(tmp_dir, policy_dir)

    def get_policy_dir(self, provider: str) -> str | None:
        """Locate the built-in OPA policy dir for a provider. Falls back to the
        shared `standard/` and `policies/` roots (where the current policies
        actually live) — the old code only checked `<provider>/standard` and
        `global/standard`, neither of which exists, so OPA never ran. Only dirs
        with NON-EMPTY .rego files count."""
        base = Path(__file__).parent / "policies"
        for d in (base / provider / "standard", base / "global" / "standard",
                  base / "standard", base):
            if d.is_dir() and any(
                p.is_file() and p.stat().st_size > 0 for p in d.rglob("*.rego")
            ):
                return str(d)
        return None
    
    async def run_opa_custom(
        self,
        tmp_dir: str,
        org_id: str,
        provider: str,
        selected_policy_ids: list[str] | None = None,
    ) -> list[dict]:
        """
        Load the org's custom Rego policies from DB + Blob Storage and evaluate
        the generated IaC against them.

        Args:
            tmp_dir: Directory with IaC files to scan
            org_id: Organization that owns the run — scopes the policy query so
                one org can never load another's policies
            provider: Cloud provider (aws, azure, gcp) — only matching policies
                are evaluated (the Terraform targets a single cloud)
            selected_policy_ids: Policy IDs the user picked for THIS run. When
                provided, evaluate exactly those; when empty/None, fall back to
                the org's enabled-by-default policies.

        Returns:
            List of OPA findings from the custom policies
        """
        all_findings = []
        custom_dir = Path(tmp_dir) / "custom_policies"
        custom_dir.mkdir(exist_ok=True)

        try:
            # Load policies from the DB for this org (+ provider), narrowed to
            # the user's selection when one was made.
            from backend.api.db.session import SessionLocal
            from backend.api.db.models import Policy
            from backend.api.services.azure_blob_service import blob_service

            db = SessionLocal()
            query = db.query(Policy).filter(
                Policy.org_id   == org_id,
                Policy.provider == provider,
            )
            if selected_policy_ids:
                # `in_` is already org-scoped above, so a selected ID that
                # belongs to another org simply matches nothing.
                query = query.filter(Policy.id.in_(selected_policy_ids))
            else:
                query = query.filter(Policy.enabled == True)
            policies = query.all()

            if not policies:
                logger.info(
                    f"[opa] no custom policies to evaluate for org={org_id} "
                    f"provider={provider} (selected={len(selected_policy_ids or [])})"
                )
                return []

            logger.info(
                f"[opa] evaluating {len(policies)} custom policies for org={org_id} "
                f"({'user-selected' if selected_policy_ids else 'org-default'})"
            )

            # Download and write each policy to disk
            for i, policy in enumerate(policies):
                try:
                    # Download Rego code from Blob Storage
                    rego_code = blob_service.download_policy(policy.blob_path)
                    
                    # Validate that we got code
                    if not rego_code or "package nephelix" not in rego_code:
                        logger.warning(
                            f"[opa] policy {policy.id} has invalid Rego code, skipping"
                        )
                        continue

                    # Write to disk for OPA evaluation
                    policy_file = custom_dir / f"custom_policy_{policy.id}.rego"
                    policy_file.write_text(rego_code, encoding="utf-8")
                    logger.info(f"[opa] loaded policy {policy.name} from blob: {policy.blob_path}")

                except Exception as e:
                    logger.error(
                        f"[opa] failed to load policy {policy.id}: {e}",
                        exc_info=True
                    )
                    continue

            # Evaluate all downloaded policies against IaC
            if any(custom_dir.glob("*.rego")):
                findings = self._eval_opa(tmp_dir, str(custom_dir))
                all_findings.extend(findings)
                logger.info(f"[opa] custom policies: {len(findings)} findings")
            else:
                logger.warning("[opa] no custom policies were downloaded")

        except Exception as e:
            logger.error(f"[opa] run_opa_custom failed: {e}", exc_info=True)

        return all_findings
    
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
                    "data.nephelix.deny",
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
                            # Canonical finding schema — see
                            # backend/shared/finding_classifier.py.
                            violations.append({
                                "tool":          "opa",
                                "type":          "POLICY",
                                "rule_id":       v.get("rule_id", "CUSTOM_POLICY"),
                                "severity":      v.get("severity", "HIGH").upper(),
                                "title":         v.get("message", "Policy violation"),
                                "file":          "main.tf",
                                "line":          0,
                                "resource":      v.get("resource", ""),
                                "version":       "",
                                "fixed_version": "",
                                "code":          "",
                                "message":       v.get("message", "Policy violation"),
                                "guideline":     v.get("guideline", ""),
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
