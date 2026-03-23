from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, TestReport

class QATestingAgent(BaseAgent):
    name = "qa_testing"
    description = ""

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        report = TestReport(all_tests_passed=True)
        state.test_report = report
        return {"test_report": report}