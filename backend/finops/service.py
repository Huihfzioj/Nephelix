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
from backend.finops.ingestion.kubernetes import fetch_k8s_costs
from backend.finops.inventory.aws import detect_orphans_aws, get_tag_coverage_aws
from backend.finops.inventory.azure import detect_orphans_azure, get_tag_coverage_azure
from backend.finops.inventory.gcp import detect_orphans_gcp, get_tag_coverage_gcp
from backend.finops.recommendations import (
    detect_anomaly_days,
    generate_comparison,
    generate_forecast,
    generate_recommendations,
)
from backend.shared.schemas.finops import (
    DuplicateAnalysis,
    FinOpsReport,
    GovernanceFinding,
    OrgCostAggregate,
    OrgCostSummaryItem,
    OrphanedResource,
    RightsizingRecommendation,
    RISPAnalysis,
    TagCostBreakdown,
    TagCoverage,
    TrafficAnalysis,
)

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
            summary, extra_recs, k8s_summary = self._fetch_summary(account, creds)

            # inventory data (non-fatal if permissions are missing)
            orphans, tag_coverage = self._fetch_inventory(account, creds)

            # rightsizing and RI/SP analysis (non-fatal)
            rightsizing   = self._fetch_rightsizing(account, creds)
            risp_analysis = self._fetch_risp(account, creds)

            # load anomaly config (use defaults if not set)
            threshold_pct, lookback_days = self._load_anomaly_config(account_id)

            budget_usd = getattr(account, "monthly_budget_usd", None)
            recs       = generate_recommendations(summary, account.cloud_type.value, budget_usd=budget_usd)
            recs.extend(extra_recs)

            # Fold K8s right-sizing recs into standard recommendations
            if k8s_summary:
                from backend.shared.schemas.finops import CostRecommendation
                for rs in k8s_summary.right_sizing[:10]:
                    recs.append(CostRecommendation(
                        type="k8s_rightsizing",
                        title=f"Right-size {rs.workload} ({rs.namespace})",
                        service=rs.namespace,
                        current_monthly_cost_usd=0.0,
                        estimated_savings_usd=round(rs.estimated_savings_usd, 2),
                        confidence="medium",
                        action=(
                            f"{rs.issue.replace('_', ' ').title()}: "
                            f"CPU {rs.cpu_requested} → {rs.cpu_recommended}, "
                            f"Mem {rs.mem_requested} → {rs.mem_recommended}"
                        ),
                        details={"pod": rs.pod, "issue": rs.issue},
                    ))

            governance         = self._fetch_governance(account, creds)
            duplicate_analysis = self._fetch_duplicate_analysis(account, creds)
            traffic_analysis   = self._fetch_traffic_analysis(account, creds)

            forecast   = generate_forecast(summary)
            anomalies  = detect_anomaly_days(summary.daily_costs, threshold_pct, lookback_days)
            comparison = generate_comparison(summary)

            # Traffic optimization recommendations
            if traffic_analysis and account.cloud_type == CloudType.AWS:
                try:
                    from backend.finops.traffic.aws import get_traffic_recommendations
                    recs.extend(get_traffic_recommendations(traffic_analysis))
                except Exception as exc:
                    logger.warning("[finops] traffic recs failed: %s", exc)

            # cache last report cost
            account.last_synced_at       = datetime.now(timezone.utc)
            account.last_report_cost_usd = summary.total_cost_usd
            account.last_report_period   = f"{summary.period_start}/{summary.period_end}"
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
                k8s_summary=k8s_summary,
                rightsizing=rightsizing,
                risp_analysis=risp_analysis,
                governance_findings=governance,
                duplicate_analysis=duplicate_analysis,
                traffic_analysis=traffic_analysis,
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
        """Returns (CostSummary, extra_recs, k8s_summary | None)."""
        extra_recs = []
        k8s_summary = None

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
        elif account.cloud_type == CloudType.KUBERNETES:
            summary, k8s_summary = fetch_k8s_costs(creds)
        else:
            raise ValueError(f"Unsupported cloud type: {account.cloud_type}")

        return summary, extra_recs, k8s_summary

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

    def _fetch_rightsizing(
        self, account: CloudAccount, creds: dict
    ) -> list[RightsizingRecommendation]:
        try:
            if account.cloud_type == CloudType.AWS:
                from backend.finops.rightsizing.aws import rightsize_aws
                return rightsize_aws(creds["access_key_id"], creds["secret_access_key"])
            if account.cloud_type == CloudType.AZURE:
                from backend.finops.rightsizing.azure import rightsize_azure
                return rightsize_azure(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
            if account.cloud_type == CloudType.GCP:
                from backend.finops.rightsizing.gcp import rightsize_gcp
                return rightsize_gcp(creds["service_account_json"], creds["project_id"])
        except Exception as exc:
            logger.warning("[finops] rightsizing failed for %s: %s", account.id, exc)
        return []

    def _fetch_governance(
        self, account: CloudAccount, creds: dict
    ) -> list[GovernanceFinding]:
        try:
            if account.cloud_type == CloudType.AWS:
                from backend.finops.governance.aws import scan_aws
                return scan_aws(creds["access_key_id"], creds["secret_access_key"])
            if account.cloud_type == CloudType.AZURE:
                from backend.finops.governance.azure import scan_azure
                return scan_azure(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
            if account.cloud_type == CloudType.GCP:
                from backend.finops.governance.gcp import scan_gcp
                return scan_gcp(creds["service_account_json"], creds["project_id"])
        except Exception as exc:
            logger.warning("[finops] governance scan failed for %s: %s", account.id, exc)
        return []

    def _fetch_duplicate_analysis(
        self, account: CloudAccount, creds: dict
    ) -> DuplicateAnalysis | None:
        try:
            if account.cloud_type == CloudType.AWS:
                from backend.finops.duplicate.aws import analyze_duplicates
                return analyze_duplicates(creds["access_key_id"], creds["secret_access_key"])
        except Exception as exc:
            logger.warning("[finops] duplicate analysis failed for %s: %s", account.id, exc)
        return None

    def _fetch_traffic_analysis(
        self, account: CloudAccount, creds: dict
    ) -> TrafficAnalysis | None:
        try:
            if account.cloud_type == CloudType.AWS:
                from backend.finops.traffic.aws import analyze_traffic
                return analyze_traffic(creds["access_key_id"], creds["secret_access_key"])
        except Exception as exc:
            logger.warning("[finops] traffic analysis failed for %s: %s", account.id, exc)
        return None

    def _fetch_risp(self, account: CloudAccount, creds: dict) -> RISPAnalysis | None:
        try:
            if account.cloud_type == CloudType.AWS:
                from backend.finops.risp.aws import analyze_risp_aws
                return analyze_risp_aws(creds["access_key_id"], creds["secret_access_key"])
        except Exception as exc:
            logger.warning("[finops] RI/SP analysis failed for %s: %s", account.id, exc)
        return None

    # ── Anomaly config ──────────────────────────────────────────────────

    def _load_anomaly_config(self, account_id: uuid.UUID) -> tuple[float, int]:
        """Return (threshold_pct, lookback_days) from DB or defaults."""
        try:
            from backend.api.models.finops import AnomalyConfig
            cfg = self.db.query(AnomalyConfig).filter_by(account_id=account_id).first()
            if cfg:
                return cfg.threshold_pct, cfg.lookback_days
        except Exception:
            pass
        return 50.0, 7

    def get_anomaly_config(self, account_id: uuid.UUID) -> dict:
        from backend.api.models.finops import AnomalyConfig
        cfg = self.db.query(AnomalyConfig).filter_by(account_id=account_id).first()
        if not cfg:
            return {"account_id": str(account_id), "threshold_pct": 50.0, "lookback_days": 7}
        return {
            "id": str(cfg.id),
            "account_id": str(cfg.account_id),
            "threshold_pct": cfg.threshold_pct,
            "lookback_days": cfg.lookback_days,
            "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
        }

    def upsert_anomaly_config(
        self, account_id: uuid.UUID, threshold_pct: float, lookback_days: int
    ) -> dict:
        from datetime import datetime, timezone
        from backend.api.models.finops import AnomalyConfig
        cfg = self.db.query(AnomalyConfig).filter_by(account_id=account_id).first()
        if cfg:
            cfg.threshold_pct = threshold_pct
            cfg.lookback_days = lookback_days
            cfg.updated_at    = datetime.now(timezone.utc)
        else:
            cfg = AnomalyConfig(
                account_id=account_id,
                threshold_pct=threshold_pct,
                lookback_days=lookback_days,
            )
            self.db.add(cfg)
        self.db.commit()
        return self.get_anomaly_config(account_id)

    # ── Tag attribution ─────────────────────────────────────────────────

    def get_tag_attribution(self, account: CloudAccount, tag_key: str) -> TagCostBreakdown:
        creds = self._load_credentials(account)
        if account.cloud_type == CloudType.AWS:
            from backend.finops.tagging.aws import get_tag_costs
            return get_tag_costs(creds["access_key_id"], creds["secret_access_key"], tag_key)
        raise ValueError(f"Tag attribution not supported for {account.cloud_type}")

    # ── Cross-account aggregation ────────────────────────────────────────

    def get_org_aggregate(self, org_id: uuid.UUID) -> OrgCostAggregate:
        accounts = self.db.query(CloudAccount).filter_by(org_id=org_id).all()
        items    = []
        by_cloud: dict[str, float] = {}
        total    = 0.0

        for acct in accounts:
            cost = getattr(acct, "last_report_cost_usd", None) or 0.0
            ctype = acct.cloud_type.value
            items.append(OrgCostSummaryItem(
                account_id=str(acct.id),
                alias=acct.alias,
                cloud_type=ctype,
                status=acct.status.value,
                last_report_cost_usd=getattr(acct, "last_report_cost_usd", None),
                last_report_period=getattr(acct, "last_report_period", None),
            ))
            total += cost
            by_cloud[ctype] = by_cloud.get(ctype, 0.0) + cost

        return OrgCostAggregate(
            org_id=str(org_id),
            total_cost_usd=round(total, 2),
            by_cloud={k: round(v, 2) for k, v in by_cloud.items()},
            accounts=items,
        )

    # ── TTL violations ───────────────────────────────────────────────────

    def get_ttl_violations(self, account: CloudAccount) -> list:
        from backend.api.models.finops import TTLPolicy
        policies = self.db.query(TTLPolicy).filter_by(account_id=account.id, enabled=True).all()
        if not policies:
            return []
        try:
            creds = self._load_credentials(account)
            if account.cloud_type == CloudType.AWS:
                from backend.finops.ttl.aws import scan_ttl_violations
                return scan_ttl_violations(
                    creds["access_key_id"], creds["secret_access_key"], policies
                )
        except Exception as exc:
            logger.warning("[finops] TTL violation scan failed for %s: %s", account.id, exc)
        return []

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
            if budget and report.forecast:
                if report.forecast.predicted_cost_usd > budget:
                    dispatch_alerts(
                        destinations, "budget_exceeded", account.alias,
                        {"budget_usd": budget,
                         "projected_usd": report.forecast.predicted_cost_usd},
                    )
                else:
                    threshold = getattr(account, "alert_threshold_pct", None) or 80.0
                    pct = report.forecast.predicted_cost_usd / budget * 100
                    if pct >= threshold:
                        dispatch_alerts(
                            destinations, "budget_approaching", account.alias,
                            {"budget_usd": budget,
                             "projected_usd": report.forecast.predicted_cost_usd,
                             "pct_used": round(pct, 1),
                             "threshold_pct": threshold},
                        )

            # Daily budget alert
            daily_budget = getattr(account, "daily_budget_usd", None)
            if daily_budget and report.summary.daily_costs:
                last_day_cost = report.summary.daily_costs[-1].cost_usd
                if last_day_cost > daily_budget:
                    dispatch_alerts(
                        destinations, "daily_budget_exceeded", account.alias,
                        {"daily_budget_usd": daily_budget,
                         "actual_usd": last_day_cost,
                         "date": report.summary.daily_costs[-1].date},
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
