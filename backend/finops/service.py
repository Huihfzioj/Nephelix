from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session as DBSession

from backend.api.core.vault import VaultManager
from backend.api.models.cloud import CloudAccount, CloudAccountStatus, CloudType
from backend.finops.alerts import dispatch_alerts
from backend.finops.ingestion.aws import fetch_aws_costs
from backend.finops.ingestion.azure import fetch_azure_costs
from backend.finops.ingestion.gcp import fetch_gcp_costs, fetch_gcp_recommender_hints
from backend.finops.inventory.aws import detect_orphans_aws, get_tag_coverage_aws
from backend.finops.inventory.azure import detect_orphans_azure, get_tag_coverage_azure
from backend.finops.inventory.gcp import detect_orphans_gcp, get_tag_coverage_gcp
from backend.finops.recommendations import (
    detect_anomaly_days,
    generate_comparison,
    generate_forecast,
    generate_recommendations,
)
from backend.shared.schemas.finops import FinOpsReport, OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)


class FinOpsService:
    def __init__(self, vault: VaultManager, db: DBSession):
        self.vault = vault
        self.db    = db

    def _load_credentials(self, account: CloudAccount) -> dict:
        raw = self.vault.get_secret(
            _resolve_vault(account, self.vault, self.db),
            account.credentials_ref,
        )
        return json.loads(raw)

    def generate_report(self, account_id: uuid.UUID) -> FinOpsReport:
        account = self.db.query(CloudAccount).filter_by(id=account_id).first()
        if not account:
            raise ValueError(f"Cloud account {account_id} not found")
        if account.status != CloudAccountStatus.ACTIVE:
            raise ValueError(f"Cloud account {account_id} is not active (status={account.status})")

        try:
            creds = self._load_credentials(account)

            # billing data
            summary, extra_recs = self._fetch_summary(account, creds)

            # inventory data (non-fatal if permissions are missing)
            orphans, tag_coverage = self._fetch_inventory(account, creds)

            budget_usd = getattr(account, "monthly_budget_usd", None)
            recs       = generate_recommendations(summary, account.cloud_type.value, budget_usd=budget_usd)
            recs.extend(extra_recs)
            forecast   = generate_forecast(summary)
            anomalies  = detect_anomaly_days(summary.daily_costs)
            comparison = generate_comparison(summary)

            account.last_synced_at = datetime.now(timezone.utc)
            self.db.commit()

            report = FinOpsReport(
                cloud_account_id=str(account.id),
                cloud_type=account.cloud_type.value,
                account_identifier=account.account_id or "",
                summary=summary,
                recommendations=recs,
                anomaly_days=anomalies,
                orphaned_resources=orphans,
                tag_coverage=tag_coverage,
                comparison=comparison,
                forecast=forecast,
                budget_usd=budget_usd,
            )

            # fire alerts if needed
            self._dispatch_alerts(account, report)

            return report

        except Exception as exc:
            logger.error("[finops] report generation failed for %s: %s", account_id, exc)
            return FinOpsReport(
                cloud_account_id=str(account.id),
                cloud_type=account.cloud_type.value,
                account_identifier=account.account_id or "",
                summary=_empty_summary(),
                error=str(exc),
            )

    # ------------------------------------------------------------------

    def _fetch_summary(self, account: CloudAccount, creds: dict):
        extra_recs = []
        if account.cloud_type == CloudType.AWS:
            summary = fetch_aws_costs(
                access_key_id=creds["access_key_id"],
                secret_access_key=creds["secret_access_key"],
            )
        elif account.cloud_type == CloudType.AZURE:
            summary = fetch_azure_costs(
                client_id=creds["client_id"],
                client_secret=creds["client_secret"],
                tenant_id=creds["tenant_id"],
                subscription_id=creds["subscription_id"],
            )
        elif account.cloud_type == CloudType.GCP:
            summary = fetch_gcp_costs(
                service_account_json=creds["service_account_json"],
                project_id=creds["project_id"],
            )
            extra_recs = fetch_gcp_recommender_hints(
                service_account_json=creds["service_account_json"],
                project_id=creds["project_id"],
            )
        else:
            raise ValueError(f"Unsupported cloud type: {account.cloud_type}")
        return summary, extra_recs

    def _fetch_inventory(
        self, account: CloudAccount, creds: dict
    ) -> tuple[list[OrphanedResource], TagCoverage | None]:
        orphans: list[OrphanedResource] = []
        tag_coverage: TagCoverage | None = None
        try:
            if account.cloud_type == CloudType.AWS:
                orphans      = detect_orphans_aws(creds["access_key_id"], creds["secret_access_key"])
                tag_coverage = get_tag_coverage_aws(creds["access_key_id"], creds["secret_access_key"])
            elif account.cloud_type == CloudType.AZURE:
                orphans      = detect_orphans_azure(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
                tag_coverage = get_tag_coverage_azure(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
            elif account.cloud_type == CloudType.GCP:
                orphans      = detect_orphans_gcp(creds["service_account_json"], creds["project_id"])
                tag_coverage = get_tag_coverage_gcp(creds["service_account_json"], creds["project_id"])
        except Exception as exc:
            logger.warning("[finops] inventory fetch failed for %s: %s", account.id, exc)
        return orphans, tag_coverage

    def _dispatch_alerts(self, account: CloudAccount, report: FinOpsReport) -> None:
        try:
            from backend.api.models.finops import AlertDestination
            destinations = self.db.query(AlertDestination).filter_by(account_id=account.id).all()
            if not destinations:
                return

            if report.anomaly_days:
                dispatch_alerts(
                    destinations, "anomaly_detected", account.alias,
                    {"anomaly_count": len(report.anomaly_days),
                     "dates": ", ".join(a.date for a in report.anomaly_days)},
                )

            budget = getattr(account, "monthly_budget_usd", None)
            if budget and report.forecast and report.forecast.predicted_cost_usd > budget:
                dispatch_alerts(
                    destinations, "budget_exceeded", account.alias,
                    {"budget_usd": budget,
                     "projected_usd": report.forecast.predicted_cost_usd},
                )

            if report.orphaned_resources:
                total_waste = sum(r.estimated_monthly_cost_usd for r in report.orphaned_resources)
                dispatch_alerts(
                    destinations, "orphan_found", account.alias,
                    {"orphan_count": len(report.orphaned_resources),
                     "estimated_waste_usd_monthly": round(total_waste, 2)},
                )
        except Exception as exc:
            logger.warning("[finops] alert dispatch failed: %s", exc)


def _resolve_vault(account: CloudAccount, vault: VaultManager, db: DBSession) -> str:
    from backend.api.models.user import Organization, User
    if account.org_id:
        org = db.query(Organization).filter_by(id=account.org_id).first()
        if org and org.vault_name:
            return org.vault_name
        raise ValueError(f"Organization {account.org_id} has no vault")
    user = db.query(User).filter_by(id=account.user_id).first()
    if user and user.personal_vault_name:
        return user.personal_vault_name
    raise ValueError(f"User {account.user_id} has no personal vault")


def _empty_summary():
    from datetime import date, timedelta
    from backend.shared.schemas.finops import CostSummary
    end   = date.today()
    start = end - timedelta(days=30)
    return CostSummary(period_start=str(start), period_end=str(end), total_cost_usd=0.0)
