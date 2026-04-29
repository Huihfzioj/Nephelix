from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import CostRecommendation, CostSummary, DailyCost, ServiceCost

logger = logging.getLogger(__name__)

_RECOMMENDER_TYPES = [
    "google.compute.instance.IdleResourceRecommender",
    "google.compute.instance.MachineTypeRecommender",
    "google.compute.disk.IdleResourceRecommender",
]


def fetch_gcp_costs(
    service_account_json: str,
    project_id: str,
    days: int = 30,
) -> CostSummary:
    """
    GCP does not expose per-day cost data without BigQuery billing export.
    We use the Compute Engine API to enumerate active resources and estimate
    spend from public pricing. Returns a best-effort CostSummary.
    """
    sa_info = json.loads(service_account_json)
    creds = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )

    compute = discovery.build("compute", "v1", credentials=creds, cache_discovery=False)

    # --- enumerate instances across all zones ---
    resource_costs: dict[str, float] = {}
    try:
        agg = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in agg.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                machine = inst.get("machineType", "").split("/")[-1]
                status  = inst.get("status", "")
                # rough monthly estimate from machine type prefix
                monthly = _estimate_instance_monthly_usd(machine, status)
                resource_costs["Compute Engine"] = resource_costs.get("Compute Engine", 0.0) + monthly
    except Exception as exc:
        logger.warning("[finops:gcp] instance enumeration failed: %s", exc)

    # --- enumerate disks ---
    try:
        disks = compute.disks().aggregatedList(project=project_id).execute()
        disk_gb = sum(
            int(d.get("sizeGb", 0))
            for zone_data in disks.get("items", {}).values()
            for d in zone_data.get("disks", [])
        )
        # Standard PD: ~$0.04/GB/month
        resource_costs["Cloud Storage / Disks"] = round(disk_gb * 0.04, 2)
    except Exception as exc:
        logger.warning("[finops:gcp] disk enumeration failed: %s", exc)

    total = sum(resource_costs.values())
    end   = date.today()
    start = end - timedelta(days=days)

    # daily estimate = flat distribution (no real daily granularity available)
    daily_cost = total / days if days else 0
    daily_costs = [
        DailyCost(date=str(start + timedelta(days=i)), cost_usd=round(daily_cost, 4))
        for i in range(days)
    ]

    by_service = sorted(
        [
            ServiceCost(
                service=svc,
                cost_usd=round(cost, 4),
                percentage=round(cost / total * 100, 2) if total else 0,
            )
            for svc, cost in resource_costs.items()
            if cost > 0
        ],
        key=lambda x: x.cost_usd,
        reverse=True,
    )

    logger.info("[finops:gcp] estimated total=$%.2f (resource-based, not billing API)", total)
    return CostSummary(
        period_start=str(start),
        period_end=str(end),
        total_cost_usd=round(total, 4),
        by_service=by_service,
        daily_costs=daily_costs,
    )


def fetch_gcp_recommender_hints(
    service_account_json: str,
    project_id: str,
) -> list[CostRecommendation]:
    """Pull idle-resource and machine-type recommendations from GCP Recommender API."""
    sa_info = json.loads(service_account_json)
    creds = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    recommender = discovery.build("recommender", "v1", credentials=creds, cache_discovery=False)

    results: list[CostRecommendation] = []
    for rec_type in _RECOMMENDER_TYPES:
        parent = f"projects/{project_id}/locations/global/recommenders/{rec_type}"
        try:
            resp = recommender.projects().locations().recommenders().recommendations().list(
                parent=parent
            ).execute()
            for rec in resp.get("recommendations", []):
                impact = rec.get("primaryImpact", {})
                if impact.get("category") != "COST":
                    continue
                cost_impact = impact.get("costProjection", {}).get("cost", {})
                savings = abs(float(cost_impact.get("units", 0)))
                results.append(CostRecommendation(
                    type="idle_service" if "Idle" in rec_type else "top_spender",
                    title=rec.get("description", rec_type),
                    service="Compute Engine",
                    current_monthly_cost_usd=0.0,
                    estimated_savings_usd=round(savings, 2),
                    confidence="high",
                    action=rec.get("stateInfo", {}).get("state", "ACTIVE"),
                    details={"recommender": rec_type, "name": rec.get("name", "")},
                ))
        except Exception as exc:
            logger.warning("[finops:gcp] recommender %s failed: %s", rec_type, exc)

    return results


def _estimate_instance_monthly_usd(machine_type: str, status: str) -> float:
    """Very rough monthly cost estimate from machine type prefix."""
    if status != "RUNNING":
        return 0.0
    # approximate on-demand prices (us-central1)
    pricing = {
        "e2-micro": 6.11, "e2-small": 13.57, "e2-medium": 27.14,
        "n1-standard-1": 24.27, "n1-standard-2": 48.55, "n1-standard-4": 97.09,
        "n2-standard-2": 52.56, "n2-standard-4": 105.12,
        "c2-standard-4": 139.20,
    }
    for prefix, price in pricing.items():
        if machine_type.startswith(prefix):
            return price
    # fallback: assume medium instance
    return 30.0
