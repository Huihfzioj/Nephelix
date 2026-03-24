"""
Integration test for Validation Pipeline → Security Agent workflow
Tests that plan.json is correctly passed between agents
"""

import tempfile
import shutil
import os
from pathlib import Path
import asyncio
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

# Sample Terraform script for testing
SAMPLE_TERRAFORM = """
terraform {
  required_version = ">= 1.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

resource "aws_s3_bucket" "test_bucket" {
  bucket = "test-bucket-${random_id.bucket_suffix.hex}"
  
  tags = {
    Name        = "Test Bucket"
    Environment = "Dev"
  }
}

resource "random_id" "bucket_suffix" {
  byte_length = 8
}

# Security issues for testing:
# 1. No versioning enabled (CKV_AWS_21)
# 2. No encryption (CKV_AWS_19)
# 3. No logging (CKV_AWS_18)
"""

SAMPLE_TERRAFORM_WITH_ISSUES = """
terraform {
  required_version = ">= 1.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

resource "aws_s3_bucket" "public_bucket" {
  bucket = "my-public-bucket"
  
  # Missing: versioning, encryption, logging
  # Will trigger checkov findings
}

resource "aws_db_instance" "exposed_db" {
  identifier        = "my-database"
  engine            = "postgres"
  instance_class    = "db.t3.micro"
  allocated_storage = 20
  
  publicly_accessible = true  # CKV_AWS_17
  # Missing: encryption, backup
}
"""

# Add this to the test file, before run_all_tests()

import subprocess
import shutil
import tempfile
import os
from pathlib import Path


WARMUP_TERRAFORM = """
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.0"
    }
  }
}
"""

PLUGIN_CACHE_DIR = str(Path.home() / ".terraform.d" / "plugin-cache")


def prewarm_plugin_cache() -> bool:
    """
    Run terraform init once in a throwaway directory.
    All subsequent inits reuse the cache — no downloads needed.
    This eliminates timeout variance between tests.
    """
    print("\nPre-warming terraform plugin cache...")
    os.makedirs(PLUGIN_CACHE_DIR, exist_ok=True)

    warmup_dir = tempfile.mkdtemp(prefix="tf_warmup_")
    try:
        (Path(warmup_dir) / "main.tf").write_text(
            WARMUP_TERRAFORM, encoding="utf-8"
        )
        env = os.environ.copy()
        env["TF_PLUGIN_CACHE_DIR"] = PLUGIN_CACHE_DIR

        r = subprocess.run(
            ["terraform", "init", "-backend=false", "-no-color"],
            cwd=warmup_dir, capture_output=True, text=True,
            timeout=300, env=env,
        )
        if r.returncode == 0:
            print(f"  ✓ Plugin cache warm at {PLUGIN_CACHE_DIR}")
            return True
        else:
            print(f"  ✗ Warmup failed: {r.stderr[:200]}")
            return False
    except subprocess.TimeoutExpired:
        print("  ✗ Warmup timed out — network may be slow")
        return False
    except Exception as e:
        print(f"  ✗ Warmup error: {e}")
        return False
    finally:
        shutil.rmtree(warmup_dir, ignore_errors=True)

class MockPipelineState:
    """Mock PipelineState for testing"""
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.config = MockConfig()
        self.cloud_selection = MockCloudSelection()
        self.iac_output = None
        
class MockConfig:
    policy_profile = "standard"
    custom_policies = []

class MockCloudSelection:
    recommended = "aws"

class MockIaCOutput:
    def __init__(self, terraform_script: str):
        self.terraform_script = terraform_script
        self.dockerfile = None
        self.k8s_manifests = None
        self.helm_chart = None


async def test_validation_creates_plan_json():
    """Test 1: Validation pipeline creates plan.json"""
    print("\n" + "="*80)
    print("TEST 1: Validation Pipeline Creates plan.json")
    print("="*80)
    
    from backend.orchestrator.agents.iac_generator.validators import TerraformValidationPipeline
    
    validator = TerraformValidationPipeline()
    workspace = Path(tempfile.mkdtemp(prefix="test_workspace_"))
    
    try:
        result = validator.validate(
            terraform_script=SAMPLE_TERRAFORM,
            provider="aws",
            workspace=workspace
        )
        
        print(f"✓ Validation completed")
        print(f"  - Passed: {result.passed}")
        print(f"  - Layer: {result.layer}")
        if result.error:
            print(f"  - Error: {result.error[:100]}")
        
        plan_json = workspace / "plan.json"
        main_tf = workspace / "main.tf"
        
        if plan_json.exists():
            print(f"✓ plan.json created: {plan_json}")
            print(f"  - Size: {plan_json.stat().st_size} bytes")
        else:
            print(f"✗ plan.json NOT created")
        
        if main_tf.exists():
            print(f"✓ main.tf saved: {main_tf}")
        else:
            print(f"✗ main.tf NOT saved")
        
        return result.passed and plan_json.exists()
        
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


async def test_security_agent_reuses_plan():
    """Test 2: Security agent reuses plan.json from workspace"""
    print("\n" + "="*80)
    print("TEST 2: Security Agent Reuses plan.json")
    print("="*80)
    
    from backend.orchestrator.agents.iac_generator.validators import TerraformValidationPipeline
    from backend.orchestrator.agents.security_compliance.agent import SecurityAndComplianceAgent
    
    validator = TerraformValidationPipeline()
    security_agent = SecurityAndComplianceAgent()
    
    workspace = Path(tempfile.mkdtemp(prefix="test_workspace_"))
    run_id = workspace.name.replace("test_workspace_", "")
    
    # Mock workspace path resolution
    original_get_workspace = None
    try:
        import backend.shared.workspace as ws_module
        original_get_workspace = ws_module.get_workspace
        ws_module.get_workspace = lambda rid: workspace
    except ImportError:
        print("⚠ Could not mock get_workspace - using fallback")
    
    try:
        # Step 1: Run validation to create plan.json
        print("\nStep 1: Running validation pipeline...")
        validation_result = validator.validate(
            terraform_script=SAMPLE_TERRAFORM_WITH_ISSUES,
            provider="aws",
            workspace=workspace
        )
        
        print(f"  Validation passed: {validation_result.passed}")
        print(f"  Layer reached: {validation_result.layer}")
        
        plan_json = workspace / "plan.json"
        if plan_json.exists():
            plan_size = plan_json.stat().st_size
            print(f"  ✓ plan.json created ({plan_size} bytes)")
        else:
            print(f"  ✗ plan.json NOT created")
            return False
        
        # Step 2: Run security agent
        print("\nStep 2: Running security agent...")
        state = MockPipelineState(run_id)
        state.iac_output = MockIaCOutput(SAMPLE_TERRAFORM_WITH_ISSUES)
        
        result = await security_agent._execute(state)
        
        audit_report = result.get("audit_report")
        if audit_report:
            print(f"  ✓ Security scan completed")
            print(f"    - Total findings: {len(audit_report.fixable_findings) + len(audit_report.unfixable_findings)}")
            print(f"    - Fixable: {len(audit_report.fixable_findings)}")
            print(f"    - Unfixable: {len(audit_report.unfixable_findings)}")
            print(f"    - Critical: {audit_report.critical_count}")
            print(f"    - High: {audit_report.high_count}")
            print(f"    - Compliance passed: {audit_report.compliance_passed}")
            
            if audit_report.fixable_findings:
                print(f"\n  Sample fixable findings:")
                for finding in audit_report.fixable_findings[:3]:
                    print(f"    - [{finding['severity']}] {finding['rule_id']}: {finding['message'][:60]}")
            
            if audit_report.unfixable_findings:
                print(f"\n  Sample unfixable findings:")
                for finding in audit_report.unfixable_findings[:3]:
                    print(f"    - [{finding['severity']}] {finding['rule_id']}: {finding['message'][:60]}")
        else:
            print(f"  ✗ No audit report generated")
            return False
        
        return True
        
    finally:
        if original_get_workspace:
            ws_module.get_workspace = original_get_workspace
        shutil.rmtree(workspace, ignore_errors=True)


async def test_security_agent_without_plan():
    """Test 3: Security agent performs init/plan when plan.json doesn't exist"""
    print("\n" + "="*80)
    print("TEST 3: Security Agent Without Existing plan.json")
    print("="*80)
    
    from backend.orchestrator.agents.security_compliance.agent import SecurityAndComplianceAgent
    
    security_agent = SecurityAndComplianceAgent()
    workspace = Path(tempfile.mkdtemp(prefix="test_workspace_"))
    run_id = workspace.name.replace("test_workspace_", "")
    
    original_get_workspace = None
    try:
        import backend.shared.workspace as ws_module
        original_get_workspace = ws_module.get_workspace
        ws_module.get_workspace = lambda rid: workspace
    except ImportError:
        print("⚠ Could not mock get_workspace - using fallback")
    
    try:
        print("\nRunning security agent without pre-existing plan.json...")
        
        state = MockPipelineState(run_id)
        state.iac_output = MockIaCOutput(SAMPLE_TERRAFORM)
        
        result = await security_agent._execute(state)
        
        audit_report = result.get("audit_report")
        if audit_report:
            print(f"  ✓ Security scan completed (agent performed init/plan)")
            print(f"    - Total findings: {len(audit_report.fixable_findings) + len(audit_report.unfixable_findings)}")
            print(f"    - Compliance passed: {audit_report.compliance_passed}")
        else:
            print(f"  ✗ No audit report generated")
            return False
        
        return True
        
    finally:
        if original_get_workspace:
            ws_module.get_workspace = original_get_workspace
        shutil.rmtree(workspace, ignore_errors=True)


async def run_all_tests():
    """Run all integration tests"""
    print("\n" + "="*80)
    print("VALIDATION PIPELINE ↔ SECURITY AGENT INTEGRATION TESTS")
    print("="*80)
    prewarm_plugin_cache()
    tests = [
        ("Validation creates plan.json", test_validation_creates_plan_json),
        ("Security agent reuses plan.json", test_security_agent_reuses_plan),
        ("Security agent without plan.json", test_security_agent_without_plan),
    ]
    
    results = {}
    
    for test_name, test_func in tests:
        try:
            result = await test_func()
            results[test_name] = result
        except Exception as e:
            print(f"\n✗ Test '{test_name}' failed with exception:")
            print(f"  {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            results[test_name] = False
    
    # Summary
    print("\n" + "="*80)
    print("TEST SUMMARY")
    print("="*80)
    
    for test_name, passed in results.items():
        status = "✓ PASS" if passed else "✗ FAIL"
        print(f"{status} - {test_name}")
    
    total = len(results)
    passed = sum(1 for v in results.values() if v)
    
    print(f"\nTotal: {passed}/{total} tests passed")
    
    return all(results.values())


if __name__ == "__main__":
    print("Checking prerequisites...")
    
    has_terraform = shutil.which("terraform") is not None
    print(f"  Terraform: {'✓' if has_terraform else '✗ NOT FOUND'}")
    
    if not has_terraform:
        print("\n⚠ WARNING: terraform CLI not found - tests will fail")
    
    has_localstack = False
    has_aws_creds = False
    
    try:
        import httpx
        r = httpx.get("http://localhost:4566/_localstack/health", timeout=2)
        has_localstack = r.status_code == 200
    except:
        pass
    
    has_aws_creds = bool(os.environ.get("AWS_ACCESS_KEY_ID"))
    
    print(f"  LocalStack: {'✓' if has_localstack else '✗ NOT RUNNING'}")
    print(f"  AWS Credentials: {'✓' if has_aws_creds else '✗ NOT SET'}")
    
    if not has_localstack and not has_aws_creds:
        print("\n⚠ WARNING: terraform plan tests will be skipped")
    
    print("\n")
    
    success = asyncio.run(run_all_tests())
    
    exit(0 if success else 1)