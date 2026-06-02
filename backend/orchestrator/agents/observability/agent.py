import logging
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState

logger = logging.getLogger(__name__)


class ObservabilityAgent(BaseAgent):
    """Post-approval deployment + observation stage.

    Runs only after the developer approves at the human-approval gate (which
    now follows the FinOps cost report). Its intended responsibilities:

      1. Apply the generated Terraform (`state.iac_output.terraform_files`)
         against the selected cloud.
      2. Observe the rollout — health checks, metrics, deployment events.
      3. Attempt to remediate problems it encounters (e.g. roll back a failed
         apply, retry transient errors) and report what happened.

    NOTE: the apply/observe/remediate engine is not yet implemented — this is
    the wired-in placeholder so the pipeline topology (FinOps → approval →
    observability) is in place. It currently no-ops without failing the run.
    """
    name = "observability"
    description = "Applies the approved Terraform and observes the deployment, remediating issues."

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        logger.info(
            "[observability] deployment stage reached for run %s "
            "(terraform apply / observe / remediate not yet implemented)",
            getattr(state, "run_id", "?"),
        )
        return {}