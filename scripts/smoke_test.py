# scripts/smoke_test.py
"""
End-to-end smoke test — runs the full pipeline on a small public repo.
Usage: python scripts/smoke_test.py
"""

import asyncio
import logging
from uuid import uuid4

logging.basicConfig(
    level   = logging.INFO,
    format  = "%(asctime)s [%(name)s] %(levelname)s — %(message)s",
)

# Small, well-known repo — fast to analyse
TEST_REPO = "https://github.com/tiangolo/fastapi"


async def main():
    from backend.shared.schemas.pipeline_state import PipelineState, PipelineConfig

    state = PipelineState(
        run_id   = str(uuid4()),
        user_id  = "smoke_test",
        repo_url = TEST_REPO,
        config   = PipelineConfig(policy_profile="standard"),
    )

    print(f"\n{'='*60}")
    print(f"  Nephelix Smoke Test")
    print(f"  Repo   : {TEST_REPO}")
    print(f"  Run ID : {state.run_id}")
    print(f"{'='*60}\n")

    # ── Stage 1: Code Intelligence ────────────────────────────────────────────
    print("Stage 1 — Code Intelligence Agent")
    from backend.orchestrator.agents.code_intelligence.agent import (
        CodeIntelligenceAgent,
    )
    ci_agent = CodeIntelligenceAgent()
    ci_result = await ci_agent._execute(state)
    state.architecture_report = ci_result["architecture_report"]

    report = state.architecture_report
    print(f"  ✓ Language   : {report.primary_language}")
    print(f"  ✓ Framework  : {report.frameworks}")
    print(f"  ✓ Ports      : {report.exposed_ports}")
    print(f"  ✓ Has Docker : {report.has_dockerfile}")
    print()

    # ── Stage 2: IaC Generator ────────────────────────────────────────────────
    print("Stage 2 — IaC Generator Agent")
    from backend.orchestrator.agents.iac_generator.agent import IacGeneratorAgent
    iac_agent  = IacGeneratorAgent()
    iac_result = await iac_agent._execute(state)
    state.iac_output = iac_result["iac_output"]

    iac = state.iac_output
    print(f"  ✓ Terraform generated : {len(iac.terraform_script)} chars")
    print(f"  ✓ Dockerfile generated: {len(iac.dockerfile)} chars")
    print(f"  ✓ K8s manifests       : {list(iac.k8s_manifests.keys())}")
    print(f"  ✓ Validation passed   : {iac.validation_passed}")
    print()

    # ── Stage 3: Security Agent ───────────────────────────────────────────────
    print("Stage 3 — Security & Compliance Agent")
    from backend.orchestrator.agents.security_compliance.agent import (
        SecurityAndComplianceAgent,
    )
    sec_agent  = SecurityAndComplianceAgent()
    sec_result = await sec_agent._execute(state)
    state.audit_report = sec_result["audit_report"]

    audit = state.audit_report
    print(f"  ✓ Compliance passed : {audit.compliance_passed}")
    print(f"  ✓ Fixable findings  : {len(audit.fixable_findings)}")
    print(f"  ✓ Unfixable findings: {len(audit.unfixable_findings)}")
    print(f"  ✓ Critical count    : {audit.critical_count}")
    print()

    # ── Summary ───────────────────────────────────────────────────────────────
    print(f"{'='*60}")
    print("  Pipeline Complete")
    status = "PASSED" if audit.compliance_passed else "BLOCKED"
    print(f"  Status : {status}")
    print(f"{'='*60}\n")

    if not audit.compliance_passed and audit.unfixable_findings:
        print("Unfixable findings:")
        for f in audit.unfixable_findings[:5]:
            print(f"  [{f.get('severity')}] {f.get('rule_id')} — {f.get('message','')[:60]}")


if __name__ == "__main__":
    asyncio.run(main())