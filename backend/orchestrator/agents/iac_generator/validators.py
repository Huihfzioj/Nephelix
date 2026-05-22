import json 
import shutil
import subprocess
import tempfile
import logging
from pathlib import Path
from dataclasses import dataclass
import os
from backend.shared.workspace import get_workspace

logger = logging.getLogger(__name__)

LOCALSTACK_ENDPOINT = "http://localhost:4566"

LOCALSTACK_AWS_PROVIDER = """
provider "aws" {{
  region                      = "{region}"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true

  endpoints {{
    ec2         = "{endpoint}"
    eks         = "{endpoint}"
    rds         = "{endpoint}"
    elasticache = "{endpoint}"
    s3          = "{endpoint}"
    iam         = "{endpoint}"
    ecr         = "{endpoint}"
    ecs         = "{endpoint}"
    lambda      = "{endpoint}"
  }}
}}
"""

@dataclass
class ValidationResult:
    passed: bool
    layer: str  # format or schema
    error: str = ""

class TerraformValidationPipeline:
    """
    Layer I : Format check -> terraform fmt -check
    Layer II : Schema check -> terraform init + terraform validate
    Layer III : terraform plan
    """

    def __init__(self):
        self.terraform_available = shutil.which("terraform") is not None
        self.localstack_available = self.check_localstack()

        if not self.terraform_available:
            logger.warning("[IaC validation] terraform CLI not found")
        
        if self.localstack_available:
            logger.info("[IaC validation] LocalStack detected - plan validation enabled")
        else:
            logger.info("[IaC validation] LocalStack not running - plan validation skipped")

    def check_localstack(self) -> bool:
        try:
            import httpx
            r = httpx.get(f"{LOCALSTACK_ENDPOINT}/_localstack/health", timeout=2)
            return r.status_code == 200
        except Exception:
            return False
    
    def validate(self, terraform_script: str, provider: str, workspace: Path | None = None) -> ValidationResult:
        if not terraform_script or not terraform_script.strip():
            return ValidationResult(
                passed=False,
                layer="format",
                error="Terraform script is empty"
            )
        
        if not self.terraform_available:
            return ValidationResult(
                passed=False,
                layer="format",
                error="Terraform not installed"
            )
        
        result = self.validate_format(terraform_script)
        if not result.passed:
            return result
        
        result = self.validate_schema(terraform_script)
        if not result.passed:
            return result
        
        if self.localstack_available:
            result = self.validate_plan(terraform_script, provider, workspace)
            if not result.passed:
                return result
            
        return ValidationResult(passed=True, layer="plan")
    
    def validate_format(self, terraform_script: str) -> ValidationResult:
        tmp_dir = tempfile.mkdtemp(prefix="nephelix_fmt_")
        try:
            (Path(tmp_dir) / "main.tf").write_text(terraform_script, encoding="utf-8")
            result = subprocess.run(
                ["terraform", "fmt", "-check", "-no-color", "main.tf"],
                cwd=tmp_dir, capture_output=True, text=True, timeout=15
            )
            if result.returncode == 2:
                return ValidationResult(
                    passed=False,
                    layer="format",
                    error=f"HCL parse error:\n{result.stderr.strip()[:500]}"
                )
            if result.returncode == 1:
                return ValidationResult(
                    passed=False,
                    layer="format",
                    error="Terraform formatting issues detected"
                )
            return ValidationResult(passed=True, layer="format")
        except subprocess.TimeoutExpired:
            return ValidationResult(
                passed=False,
                layer="format",
                error="terraform fmt timed out"
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def validate_schema(self, terraform_script: str) -> ValidationResult:
        tmp_dir = tempfile.mkdtemp(prefix="nephelix_validate_")
        try:
            (Path(tmp_dir) / "main.tf").write_text(terraform_script, encoding="utf-8")

            env = os.environ.copy()
            env["TF_PLUGIN_CACHE_DIR"] = str(
                Path.home() / ".terraform.d" / "plugin-cache"
            )
            init = subprocess.run(
                ["terraform", "init", "-backend=false", "-no-color"],
                cwd=tmp_dir, capture_output=True, text=True, timeout=300, env=env
            )
            if init.returncode != 0:
                return ValidationResult(
                    passed=False,
                    layer="validate",
                    error=f"terraform init failed:\n{init.stderr.strip()[:500]}"
                )
            val = subprocess.run(
                ["terraform", "validate", "-json", "-no-color"],
                cwd=tmp_dir, capture_output=True, text=True, timeout=30
            )
            return self.parse_validate_json(val.stdout, val.stderr, val.returncode)
        except subprocess.TimeoutExpired:
            return ValidationResult(
                passed=False,
                layer="validate",
                error="terraform validate timed out"
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def parse_validate_json(self, stdout, stderr, returncode) -> ValidationResult:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            if returncode == 0:
                return ValidationResult(passed=True, layer="validate")
            return ValidationResult(
                passed=False,
                layer="validate",
                error=stderr.strip()[:500]
            )
        if data.get("valid"):
            return ValidationResult(passed=True, layer="validate")
        
        error_lines = []
        for d in data.get("diagnostics", []):
            severity = d.get("severity", "error").upper()
            summary = d.get("summary", "")
            detail = d.get("detail", "")
            location = ""
            if d.get("range"):
                start = d["range"].get("start", {})
                filename = d["range"].get("filename", "main.tf")
                location = f"({filename}:{start.get("line", "?")})"
            error_lines.append(
                f"[{severity}] {location} {summary}"
                + (f"\n -> {detail[:200]}" if detail else "")
            )
        return ValidationResult(
            passed=False,
            layer="validate",
            error="\n".join(error_lines)
        )
    
    @staticmethod
    def _normalize_provider(provider: str) -> str:
        """Map any cloud / Terraform-provider spelling to a canonical key.

        The agent passes the cloud name ('aws' / 'azure' / 'gcp'), but the
        old routing compared against Terraform provider names ('azurerm' /
        'google') — which never matched, so Azure and GCP plan validation
        was silently skipped on every run.
        """
        p = str(provider or "").lower()
        if "aws" in p:
            return "aws"
        if "azur" in p:                       # azure, azurerm
            return "azure"
        if "gcp" in p or "google" in p:
            return "gcp"
        return p

    def validate_plan(self, terraform_script: str, provider: str, workspace: Path | None) -> ValidationResult:
        """Routes to correct plan strategy based on provider and credential availability"""
        prov = self._normalize_provider(provider)
        if prov == "aws":
            return self.plan_aws(terraform_script, workspace)
        elif prov == "gcp":
            return self.plan_google(terraform_script, workspace)
        elif prov == "azure":
            return self.plan_azure(terraform_script, workspace)
        else:
            logger.warning(f"[IaC validation] unknown provider '{provider}' - skipping plan")
            return ValidationResult(
                passed=True,
                layer="plan",
                error=f"skipped - unsupported provider: {provider}"
            )
    def plan_aws(self, terraform_script: str, workspace: Path | None) -> ValidationResult:
        has_real_creds = bool(
            os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY")
        )

        if has_real_creds:
            logger.info(("[IaC validation] AWS plan using real credentials"))
            return self.run_plan(
                terraform_script=terraform_script,
                env_overrides={},
                provider_override=None
            )
        
        if self.localstack_available:
            logger.info("[IaC validation] AWS plan using LocalStack")
            region = os.environ.get("AWS_DEFAULT_REGION", "eu-west-1")
            provider_override = LOCALSTACK_AWS_PROVIDER.format(
                region   = region,
                endpoint = LOCALSTACK_ENDPOINT,
            )
            env_overrides = {
                "AWS_ACCESS_KEY_ID":     "test",
                "AWS_SECRET_ACCESS_KEY": "test",
                "AWS_DEFAULT_REGION":    region,
            }
            return self.run_plan(
                terraform_script=terraform_script,
                env_overrides=env_overrides,
                provider_override=provider_override,
                workspace =  workspace
            )
        logger.warning("[IaC validation] AWS plan skipped - no credentials and LocalStack detected")
        return ValidationResult(
            passed=True,
            layer="plan",
            error="skipped - no AWS credentials and LocalStack not running"
        )
    
    def plan_google(self, terraform_script: str, workspace: Path | None) -> ValidationResult:
        has_creds = bool(
            os.environ.get("GOOGLE_CREDENTIALS")
            or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        )

        if not has_creds:
            logger.warning("[IaC validation] GCP plan skipped — GOOGLE_CREDENTIALS not set")
            return ValidationResult(
                passed=True, layer="plan",
                error="skipped — GOOGLE_CREDENTIALS not set"
            )
        
        logger.info("[IaC validation] GCP plan using real credentials")
        return self.run_plan(
            terraform_script  = terraform_script,
            env_overrides     = {},
            provider_override = None,
            workspace = workspace 
        )
    
    def plan_azure(self, terraform_script: str, workspace: Path | None) -> ValidationResult:
        has_creds = bool(
            os.environ.get("ARM_CLIENT_ID")
            and os.environ.get("ARM_CLIENT_SECRET")
            and os.environ.get("ARM_TENANT_ID")
            and os.environ.get("ARM_SUBSCRIPTION_ID")
        )

        if not has_creds:
            logger.warning("[IaC validation] Azure plan skipped — ARM_* credentials not set")
            return ValidationResult(
                passed=True, layer="plan",
                error="skipped — ARM_CLIENT_ID / ARM_CLIENT_SECRET / ARM_TENANT_ID / ARM_SUBSCRIPTION_ID not set"
            )
        
        logger.info("[validation] Azure plan using real credentials")
        return self.run_plan(
            terraform_script  = terraform_script,
            env_overrides     = {},
            provider_override = None,
            workspace = workspace
        )
    def run_plan(self, terraform_script: str, env_overrides: dict, provider_override: str | None, workspace: Path | None) -> ValidationResult:
        tmp_dir = tempfile.mkdtemp(prefix="nephelix_plan_")
        try:
            if provider_override:
                script = (
                    provider_override + "\n" + self.strip_provider_block(terraform_script)
                )
            else :
                script = terraform_script
            
            (Path(tmp_dir) / "main.tf").write_text(script, encoding="utf-8")
            env = os.environ.copy()
            env.update(env_overrides)
            env["TF_PLUGIN_CACHE_DIR"] = str(
                Path.home() / ".terraform.d" / "plugin-cache"
            )
            os.makedirs(env["TF_PLUGIN_CACHE_DIR"], exist_ok=True)

            init = subprocess.run(
                ["terraform", "init", "-backend=false", "-no-color"],
                cwd=tmp_dir, capture_output=True, text=True,
                timeout=180, env=env
            )
            if init.returncode != 0:
                return ValidationResult(
                    passed=False,
                    layer="plan",
                    error=f"Terraform init failed:\n{init.stderr.strip()[:500]}"
                )
            #retry once on lock file inconsistency
            plan = None
            for _ in range(2):
                try:
                    plan = subprocess.run(
                        ["terraform", "plan", "-out", "plan.out", "-no-color"],
                        cwd=tmp_dir, capture_output=True, text=True,
                        timeout=120, env=env
                    )

                    if "Inconsistent dependency lock file" in plan.stderr:
                        subprocess.run(
                            ["terraform", "init", "-no-color"],
                            cwd=tmp_dir, capture_output=True,
                            text=True, env=env,
                        )
                        continue
                    break
                except subprocess.TimeoutExpired:
                    return ValidationResult(
                        passed=False, layer="plan",
                        error="terraform plan timed out after 120s"
                    )
                except Exception as e:
                    return ValidationResult(
                        passed=False,
                        layer="plan",
                        error=f"terraform plan error: {e}"
                    )
            
            if plan is None or plan.returncode not in (0, 1):
                            return ValidationResult(
                                passed=False, layer="plan",
                                error=f"terraform plan failed:\n{(plan.stderr if plan else '').strip()[:500]}"
                            )
            
            if workspace is not None:
                # Persist the ORIGINAL script as the deliverable main.tf —
                # never `script`, which on the LocalStack path carries a
                # provider block pointed at localhost:4566 (not appliable
                # to a real cloud). plan.json still comes from plan.out.
                self.save_plan_json(tmp_dir, terraform_script, env, workspace)

            return ValidationResult(passed=True, layer="plan")

        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def strip_provider_block(self, terraform_script: str) -> str:
        """Remove every `provider "<name>" { ... }` block so a validation-only
        provider can be injected without collisions.

        Brace-balanced — the old `\\{[^}]*\\}` regex stopped at the first `}`,
        so a provider block with a nested block (endpoints {}, assume_role {})
        was only partially stripped; and it matched `aws` only, leaving
        azurerm / google provider blocks behind.
        """
        import re
        pat = re.compile(r'provider\s+"[^"]+"\s*\{')
        out: list[str] = []
        i = 0
        while True:
            m = pat.search(terraform_script, i)
            if not m:
                out.append(terraform_script[i:])
                break
            out.append(terraform_script[i:m.start()])
            depth = 1
            j = m.end()
            while j < len(terraform_script) and depth:
                ch = terraform_script[j]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                j += 1
            i = j
        return "".join(out).strip()
    
    def save_plan_json(self, tmp_dir: str, script: str, env: dict, workspace: Path) -> None:
        plan_json_path = workspace / "plan.json"
        main_tf_path   = workspace / "main.tf"

        try:
            # Save main.tf to workspace
            main_tf_path.write_text(script, encoding="utf-8")

            # Generate plan.json from plan.out (already in tmp_dir)
            with open(plan_json_path, "w", encoding="utf-8") as f:
                r = subprocess.run(
                    ["terraform", "show", "-json", "plan.out"],
                    cwd=tmp_dir, stdout=f,
                    capture_output=False, text=True,
                    timeout=30, env=env,
                )

            if plan_json_path.exists() and plan_json_path.stat().st_size > 10:
                logger.info(f"[validation] plan.json saved to workspace")
            else:
                logger.warning("[validation] plan.json empty — Security Agent OPA will skip")

        except Exception as e:
            logger.warning(f"[validation] could not save plan.json: {e}")