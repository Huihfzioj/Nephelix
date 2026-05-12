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
    detect_service_anomalies,
    generate_comparison,
    generate_forecast,
    generate_recommendations,
)
from backend.shared.schemas.finops import (
    DiscoveredResource,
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

            forecast          = generate_forecast(summary)
            anomalies         = detect_anomaly_days(summary.daily_costs, threshold_pct, lookback_days)
            service_anomalies = detect_service_anomalies(summary.daily_by_service, threshold_pct)
            comparison        = generate_comparison(summary)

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

            # persist anomalies and recommendations for the approval queue
            new_anomaly_days = self._upsert_anomalies(account_id, summary.daily_costs, threshold_pct, lookback_days)
            self._upsert_service_anomalies(account_id, service_anomalies)
            self._upsert_recommendations(account_id, recs, rightsizing)
            # discover all resources and auto-assign those matching pool rules
            discovered  = self._fetch_all_resources(account, creds)
            cost_map    = self._fetch_resource_costs(account, creds)
            self._apply_pool_rules(account_id, account, discovered, cost_map)
            self._refresh_pool_costs(account_id, cost_map)
            self._dispatch_pool_budget_alerts(account)

            report = FinOpsReport(
                cloud_account_id=str(account.id),
                cloud_type=account.cloud_type.value,
                account_identifier=account.account_id or "",
                summary=summary,
                recommendations=recs,
                anomaly_days=anomalies,
                service_anomalies=service_anomalies,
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
            self._dispatch_alerts(account, report, new_anomaly_days)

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
            try:
                from backend.finops.risp.azure import detect_hybrid_benefit_opportunities
                extra_recs = detect_hybrid_benefit_opportunities(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
            except Exception as _exc:
                logger.warning("[finops] Azure HBB detection failed: %s", _exc)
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

    def _fetch_resource_costs(
        self, account: CloudAccount, creds: dict
    ) -> dict[str, float]:
        """Fetch actual billed cost per resource from the cloud billing API.

        Returns {resource_id_lower: cost_usd} for the last 30 days.
        Non-fatal — returns {} on any error so the rest of report generation continues.
        """
        try:
            if account.cloud_type == CloudType.AWS:
                from backend.finops.billing.aws import get_resource_costs
                return get_resource_costs(creds["access_key_id"], creds["secret_access_key"])
            if account.cloud_type == CloudType.AZURE:
                from backend.finops.billing.azure import get_resource_costs
                return get_resource_costs(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
            if account.cloud_type == CloudType.GCP:
                from backend.finops.billing.gcp import get_resource_costs
                return get_resource_costs(creds["service_account_json"], creds["project_id"])
        except Exception as exc:
            logger.warning("[finops] resource cost fetch failed for %s: %s", account.id, exc)
        return {}

    def _refresh_pool_costs(
        self, account_id: uuid.UUID, cost_map: dict[str, float]
    ) -> None:
        """Backfill cost_usd on existing pool assignments using actual billing data.

        Called after every report generation and sync so the chargeback panel
        always reflects real spend rather than stale estimates or NULL.
        """
        if not cost_map:
            return
        try:
            from backend.api.models.pools import ResourcePoolAssignment
            assignments = (
                self.db.query(ResourcePoolAssignment)
                .filter_by(cloud_account_id=account_id)
                .all()
            )
            updated = 0
            for a in assignments:
                cost = cost_map.get(_cost_lookup_key(a.resource_id, a.resource_type))
                if cost and cost > 0:
                    a.cost_usd = round(cost, 2)
                    updated += 1
            if updated:
                self.db.commit()
                logger.info(
                    "[finops] refreshed costs for %d pool assignments on account %s",
                    updated, account_id,
                )
        except Exception as exc:
            logger.warning("[finops] pool cost refresh failed for %s: %s", account_id, exc)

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
            if account.cloud_type == CloudType.AZURE:
                from backend.finops.risp.azure import analyze_risp_azure
                return analyze_risp_azure(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
        except Exception as exc:
            logger.warning("[finops] RI/SP analysis failed for %s: %s", account.id, exc)
        return None

    def sync_pool_resources(self, pool_id: uuid.UUID, user_id: uuid.UUID) -> dict:
        """Discover all resources from relevant accounts and apply this pool's rules.

        Returns how many new assignments were created and how many resources were scanned.
        """
        from backend.api.models.pools import Pool, PoolAssignmentRule
        from backend.api.models.cloud import CloudAccount, CloudAccountStatus

        pool = self.db.query(Pool).filter_by(id=pool_id).first()
        if not pool:
            raise ValueError(f"Pool {pool_id} not found")

        rules = self.db.query(PoolAssignmentRule).filter_by(pool_id=pool_id).all()
        if not rules:
            return {"newly_assigned": 0, "scanned": 0, "message": "No rules defined for this pool"}

        # Resolve which cloud accounts to scan
        filter_clause = (
            CloudAccount.org_id == pool.org_id
            if pool.org_id
            else CloudAccount.user_id == user_id
        )
        all_accounts = (
            self.db.query(CloudAccount)
            .filter(filter_clause, CloudAccount.status == CloudAccountStatus.ACTIVE)
            .all()
        )

        rule_account_ids = {str(r.account_id) for r in rules
                            if r.rule_type == "account" and r.account_id}
        needs_all = any(r.rule_type in ("cloud_type", "name_pattern", "tag") for r in rules)
        accounts_to_scan = (
            all_accounts if needs_all
            else [a for a in all_accounts if str(a.id) in rule_account_ids]
        )

        newly_assigned = 0
        total_scanned  = 0

        for account in accounts_to_scan:
            try:
                creds      = self._load_credentials(account)
                discovered = self._fetch_all_resources(account, creds)
                cost_map   = self._fetch_resource_costs(account, creds)
                total_scanned  += len(discovered)
                newly_assigned += self._apply_single_pool_rules(pool_id, rules, account, discovered, cost_map)
                self._refresh_pool_costs(account.id, cost_map)
            except Exception as exc:
                logger.warning("[finops] sync pool %s account %s: %s", pool_id, account.id, exc)

        return {"newly_assigned": newly_assigned, "scanned": total_scanned}

    def _apply_single_pool_rules(
        self,
        pool_id: uuid.UUID,
        rules: list,
        account,
        discovered: list[DiscoveredResource],
        cost_map: dict[str, float] | None = None,
    ) -> int:
        """Apply one pool's rules against a discovered-resource list. Returns new assignment count."""
        import re as _re
        from backend.api.models.pools import ResourcePoolAssignment

        count = 0
        _cm   = cost_map or {}

        def _upsert(r: DiscoveredResource):
            nonlocal count
            actual_cost = _cm.get(_cost_lookup_key(r.resource_id, r.resource_type)) or r.monthly_cost_usd or None
            exists = self.db.query(ResourcePoolAssignment).filter_by(
                pool_id=pool_id, resource_id=r.resource_id
            ).first()
            if exists:
                exists.tags = r.tags or {}
                if actual_cost:
                    exists.cost_usd = round(actual_cost, 2)
                count += 1
                return
            self.db.add(ResourcePoolAssignment(
                pool_id=pool_id,
                cloud_account_id=account.id,
                resource_id=r.resource_id,
                resource_type=r.resource_type,
                resource_name=r.name,
                assigned_by="auto",
                cost_usd=round(actual_cost, 2) if actual_cost else None,
                tags=r.tags or {},
            ))
            count += 1

        for rule in rules:
            if rule.rule_type == "account":
                if str(rule.account_id) != str(account.id):
                    continue
                for r in discovered:
                    _upsert(r)

            elif rule.rule_type == "cloud_type":
                if rule.cloud_type != account.cloud_type.value:
                    continue
                for r in discovered:
                    _upsert(r)

            elif rule.rule_type == "tag" and rule.tag_key:
                for r in discovered:
                    if r.tags.get(rule.tag_key) == rule.tag_value:
                        _upsert(r)

            elif rule.rule_type == "name_pattern" and rule.name_pattern:
                try:
                    pat = _re.compile(rule.name_pattern, _re.IGNORECASE)
                except _re.error:
                    continue
                for r in discovered:
                    if pat.search(r.name) or pat.search(r.resource_id):
                        _upsert(r)

        self.db.commit()
        return count

    def _fetch_all_resources(
        self, account: CloudAccount, creds: dict
    ) -> list[DiscoveredResource]:
        """Return every resource visible in the account, non-fatal on error."""
        try:
            if account.cloud_type == CloudType.AZURE:
                from backend.finops.inventory.azure import list_all_resources_azure
                return list_all_resources_azure(
                    creds["client_id"], creds["client_secret"],
                    creds["tenant_id"], creds["subscription_id"],
                )
            if account.cloud_type == CloudType.AWS:
                from backend.finops.inventory.aws import list_all_resources_aws
                return list_all_resources_aws(
                    creds["access_key_id"], creds["secret_access_key"]
                )
            if account.cloud_type == CloudType.GCP:
                from backend.finops.inventory.gcp import list_all_resources_gcp
                return list_all_resources_gcp(
                    creds["service_account_json"], creds["project_id"]
                )
            if account.cloud_type == CloudType.KUBERNETES:
                from backend.finops.inventory.kubernetes import list_all_resources_k8s
                return list_all_resources_k8s(creds)
        except Exception as exc:
            logger.warning("[finops] resource discovery failed for %s: %s", account.id, exc)
        return []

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
        if account.cloud_type == CloudType.AZURE:
            from backend.finops.tagging.azure import get_tag_costs as get_tag_costs_azure
            return get_tag_costs_azure(
                creds["client_id"], creds["client_secret"],
                creds["tenant_id"], creds["subscription_id"],
                tag_key,
            )
        if account.cloud_type == CloudType.GCP:
            from backend.finops.tagging.gcp import get_tag_costs as get_tag_costs_gcp
            return get_tag_costs_gcp(creds["service_account_json"], creds["project_id"], tag_key)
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

    def _upsert_anomalies(self, account_id, daily_costs, threshold_pct, lookback_days) -> list:
        """Persist newly detected anomaly days; skip dates already reviewed (snoozed/FP/resolved).

        Returns only the anomaly days that were freshly inserted (not previously seen),
        so callers can fire alerts exactly once per new detection.
        """
        new_anomaly_days = []
        try:
            import statistics as _stats
            from backend.api.models.actions import CostAnomaly
            from backend.finops.recommendations import detect_anomaly_days

            if not daily_costs:
                return new_anomaly_days

            costs = [d.cost_usd for d in daily_costs]
            mean  = _stats.mean(costs) if costs else 0.0

            anomaly_days = detect_anomaly_days(daily_costs, threshold_pct, lookback_days)
            for a in anomaly_days:
                deviation_pct = round((a.cost_usd - mean) / mean * 100, 1) if mean > 0 else 0.0
                expected      = round(mean, 2)

                existing = self.db.query(CostAnomaly).filter_by(
                    cloud_account_id=account_id, detected_date=a.date
                ).first()
                if existing and existing.status != "active":
                    continue  # respect user's snooze / FP decision
                if not existing:
                    self.db.add(CostAnomaly(
                        cloud_account_id=account_id,
                        detected_date=a.date,
                        actual_cost_usd=a.cost_usd,
                        expected_cost_usd=expected,
                        deviation_pct=deviation_pct,
                    ))
                    new_anomaly_days.append(a)   # alert only for genuinely new detections
                else:
                    existing.actual_cost_usd   = a.cost_usd
                    existing.expected_cost_usd = expected
                    existing.deviation_pct     = deviation_pct
            self.db.commit()
        except Exception as exc:
            logger.warning("[finops] anomaly upsert failed: %s", exc)
        return new_anomaly_days

    def _upsert_service_anomalies(self, account_id, service_anomalies) -> None:
        """Persist per-service anomaly days; skip dates already reviewed."""
        try:
            from backend.api.models.actions import ServiceCostAnomaly
            for a in service_anomalies:
                existing = self.db.query(ServiceCostAnomaly).filter_by(
                    cloud_account_id=account_id,
                    detected_date=a.detected_date,
                    service_name=a.service,
                ).first()
                if existing and existing.status != "active":
                    continue
                if not existing:
                    self.db.add(ServiceCostAnomaly(
                        cloud_account_id=account_id,
                        detected_date=a.detected_date,
                        service_name=a.service,
                        actual_cost_usd=a.actual_cost_usd,
                        expected_cost_usd=a.expected_cost_usd,
                        deviation_pct=a.deviation_pct,
                        z_score=a.z_score,
                    ))
                else:
                    existing.actual_cost_usd  = a.actual_cost_usd
                    existing.expected_cost_usd = a.expected_cost_usd
                    existing.deviation_pct    = a.deviation_pct
                    existing.z_score          = a.z_score
            self.db.commit()
        except Exception as exc:
            logger.warning("[finops] service anomaly upsert failed: %s", exc)

    def _upsert_recommendations(self, account_id, recs, rightsizing) -> None:
        """Persist new recommendations; never overwrite already-reviewed rows."""
        try:
            from backend.api.models.actions import RecommendationAction
            from backend.shared.schemas.finops import CostRecommendation, RightsizingRecommendation

            def _upsert(rec_type: str, resource_id: str | None, resource_type: str | None,
                        title: str, description: str | None, savings: float | None):
                existing = self.db.query(RecommendationAction).filter_by(
                    cloud_account_id=account_id, title=title
                ).first()
                if existing:
                    return  # never downgrade a reviewed recommendation
                self.db.add(RecommendationAction(
                    cloud_account_id=account_id,
                    recommendation_type=rec_type,
                    resource_id=resource_id,
                    resource_type=resource_type,
                    title=title,
                    description=description,
                    potential_savings_usd=savings,
                ))

            for r in recs:
                _upsert(
                    rec_type=getattr(r, "type", "cost"),
                    resource_id=None,
                    resource_type=getattr(r, "service", None),
                    title=getattr(r, "title", str(r)),
                    description=getattr(r, "action", None),
                    savings=getattr(r, "estimated_savings_usd", None),
                )

            for r in rightsizing:
                _upsert(
                    rec_type="rightsizing",
                    resource_id=getattr(r, "resource_id", None),
                    resource_type=getattr(r, "resource_type", None),
                    title=getattr(r, "recommendation", str(r)),
                    description=getattr(r, "current_type", None),
                    savings=getattr(r, "estimated_savings_usd", None),
                )

            self.db.commit()
        except Exception as exc:
            logger.warning("[finops] recommendation upsert failed: %s", exc)

    def _apply_pool_rules(
        self,
        account_id: uuid.UUID,
        account: CloudAccount,
        discovered: list[DiscoveredResource],
        cost_map: dict[str, float] | None = None,
    ) -> None:
        """Auto-assign every discovered resource that matches a pool's assignment rules."""
        try:
            import re as _re
            from backend.api.models.pools import Pool, PoolAssignmentRule, ResourcePoolAssignment

            if not discovered:
                return

            # Find all pools owned by this account's user or org
            if account.user_id:
                pools = self.db.query(Pool).filter(Pool.user_id == account.user_id).all()
            elif account.org_id:
                pools = self.db.query(Pool).filter(Pool.org_id == account.org_id).all()
            else:
                return

            if not pools:
                return

            pool_ids = [p.id for p in pools]
            rules = (
                self.db.query(PoolAssignmentRule)
                .filter(PoolAssignmentRule.pool_id.in_(pool_ids))
                .order_by(PoolAssignmentRule.priority)
                .all()
            )
            if not rules:
                return

            _cm = cost_map or {}

            def _upsert(pool_id, r: DiscoveredResource):
                # Real billing cost takes precedence over inventory estimate
                actual_cost = _cm.get(_cost_lookup_key(r.resource_id, r.resource_type)) or r.monthly_cost_usd or None
                exists = self.db.query(ResourcePoolAssignment).filter_by(
                    pool_id=pool_id, resource_id=r.resource_id
                ).first()
                if exists:
                    exists.tags = r.tags or {}
                    if actual_cost:
                        exists.cost_usd = round(actual_cost, 2)
                    return
                self.db.add(ResourcePoolAssignment(
                    pool_id=pool_id,
                    cloud_account_id=account_id,
                    resource_id=r.resource_id,
                    resource_type=r.resource_type,
                    resource_name=r.name,
                    assigned_by="auto",
                    cost_usd=round(actual_cost, 2) if actual_cost else None,
                    tags=r.tags or {},
                ))

            for rule in rules:
                if rule.rule_type == "account":
                    if str(rule.account_id) != str(account_id):
                        continue
                    for r in discovered:
                        _upsert(rule.pool_id, r)

                elif rule.rule_type == "cloud_type":
                    if rule.cloud_type != account.cloud_type.value:
                        continue
                    for r in discovered:
                        _upsert(rule.pool_id, r)

                elif rule.rule_type == "tag" and rule.tag_key:
                    for r in discovered:
                        if r.tags.get(rule.tag_key) == rule.tag_value:
                            _upsert(rule.pool_id, r)

                elif rule.rule_type == "name_pattern" and rule.name_pattern:
                    try:
                        pat = _re.compile(rule.name_pattern, _re.IGNORECASE)
                    except _re.error:
                        continue
                    for r in discovered:
                        if pat.search(r.name) or pat.search(r.resource_id):
                            _upsert(rule.pool_id, r)

            self.db.commit()
            logger.info("[finops] pool rule application complete for account %s", account_id)
        except Exception as exc:
            logger.warning("[finops] pool rule application failed: %s", exc)

    def _dispatch_alerts(
        self, account: CloudAccount, report: FinOpsReport, new_anomaly_days: list | None = None
    ) -> None:
        try:
            from backend.api.models.finops import AlertDestination
            destinations = self.db.query(AlertDestination).filter_by(account_id=account.id).all()
            if not destinations:
                return

            # Only alert for anomaly days that are freshly inserted this run,
            # not days that were already in the DB from a previous report.
            if new_anomaly_days:
                dispatch_alerts(
                    destinations, "anomaly_detected", account.alias,
                    {"anomaly_count": len(new_anomaly_days),
                     "dates": ", ".join(a.date for a in new_anomaly_days)},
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

    def _dispatch_pool_budget_alerts(self, account: CloudAccount) -> None:
        """Fire pool_budget_exceeded alerts for any pool whose spend exceeds its budget."""
        try:
            from datetime import date
            from backend.api.models.finops import AlertDestination
            from backend.api.models.pools import Pool, ResourcePoolAssignment

            destinations = self.db.query(AlertDestination).filter_by(account_id=account.id).all()
            if not destinations:
                return

            if account.user_id:
                pools = self.db.query(Pool).filter(Pool.user_id == account.user_id).all()
            elif account.org_id:
                pools = self.db.query(Pool).filter(Pool.org_id == account.org_id).all()
            else:
                return

            today        = date.today()
            days_elapsed = max(today.day, 1)

            for pool in pools:
                assignments = (
                    self.db.query(ResourcePoolAssignment).filter_by(pool_id=pool.id).all()
                )
                total     = round(sum(a.cost_usd or 0.0 for a in assignments), 2)
                daily_avg = round(total / days_elapsed, 2)

                if pool.monthly_budget_usd and pool.monthly_budget_usd > 0 and total > pool.monthly_budget_usd:
                    dispatch_alerts(
                        destinations, "pool_budget_exceeded", account.alias,
                        {
                            "pool":        pool.name,
                            "budget_type": "monthly",
                            "budget_usd":  pool.monthly_budget_usd,
                            "actual_usd":  total,
                            "overage_usd": round(total - pool.monthly_budget_usd, 2),
                        },
                    )

                if pool.daily_budget_usd and pool.daily_budget_usd > 0 and daily_avg > pool.daily_budget_usd:
                    dispatch_alerts(
                        destinations, "pool_budget_exceeded", account.alias,
                        {
                            "pool":        pool.name,
                            "budget_type": "daily_avg",
                            "budget_usd":  pool.daily_budget_usd,
                            "actual_usd":  daily_avg,
                            "overage_usd": round(daily_avg - pool.daily_budget_usd, 2),
                        },
                    )

                if pool.total_budget_usd and pool.total_budget_usd > 0 and total > pool.total_budget_usd:
                    dispatch_alerts(
                        destinations, "pool_budget_exceeded", account.alias,
                        {
                            "pool":        pool.name,
                            "budget_type": "total_cap",
                            "budget_usd":  pool.total_budget_usd,
                            "actual_usd":  total,
                            "overage_usd": round(total - pool.total_budget_usd, 2),
                        },
                    )
        except Exception as exc:
            logger.warning("[finops] pool budget alert dispatch failed: %s", exc)


def _cost_lookup_key(resource_id: str, resource_type: str) -> str:
    """Normalize a resource_id to the key format used by the billing cost_map.

    AWS Cost Explorer returns bare resource IDs/names, not always ARNs:
    - S3 buckets: Cost Explorer returns 'bucket-name', inventory stores 'arn:aws:s3:::bucket-name'
    - EC2/EBS/RDS/Lambda: IDs/ARNs match, no transformation needed
    """
    rid = resource_id.lower()
    if resource_type == "s3_bucket" and rid.startswith("arn:aws:s3:::"):
        return rid[len("arn:aws:s3:::"):]
    return rid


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
