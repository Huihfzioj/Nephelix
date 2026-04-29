from __future__ import annotations

import logging
import os
import uuid
from typing import Any

from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState

logger = logging.getLogger(__name__)


class FinOpsAgent(BaseAgent):
    name        = "finops"
    description = "Fetches post-deployment cloud cost data and generates optimisation recommendations."

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        from backend.api.core.vault import VaultManager
        from backend.api.db.session import SessionLocal
        from backend.api.models.cloud import CloudAccount, CloudAccountStatus
        from backend.finops.service import FinOpsService

        subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "")
        resource_group  = os.environ.get("VAULT_RESOURCE_GROUP", "nephelix-vaults-rg")
        location        = os.environ.get("AZURE_LOCATION", "eastus")

        db = SessionLocal()
        try:
            vault = VaultManager(subscription_id, resource_group, location)
            svc   = FinOpsService(vault=vault, db=db)

            # find active cloud accounts for this pipeline's user
            accounts = (
                db.query(CloudAccount)
                .filter(
                    CloudAccount.user_id == uuid.UUID(state.user_id),
                    CloudAccount.status  == CloudAccountStatus.active,
                )
                .all()
            )

            if not accounts:
                logger.info("[finops] no active cloud accounts for user %s", state.user_id)
                return {"finops_reports": []}

            reports = []
            for account in accounts:
                logger.info("[finops] generating report for account %s (%s)",
                            account.alias, account.cloud_type.value)
                report = svc.generate_report(account.id)
                reports.append(report.model_dump())

            return {"finops_reports": reports}
        finally:
            db.close()
