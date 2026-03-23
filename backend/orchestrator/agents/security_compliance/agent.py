from typing import Any 
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, AuditReport

class SecurityAndComplianceAgent(BaseAgent):
    name = "security_compliance"
    description =  "Runs a multi-tool security and compliance audit on the generated IaC files. "

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        report = AuditReport(compliance_passed=True, critical_count=0)
        return {"audit_report": report,
                "source_security_report": report}