from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import TagCostBreakdown, TagCostEntry

logger = logging.getLogger(__name__)

_ASSET_BASE = "https://cloudasset.googleapis.com/v1"

# Machine type → approximate monthly cost (us-central1 on-demand, same table as rightsizing)
_MACHINE_PRICES: dict[str, float] = {
    "n1-standard-1": 0.0475,  "n1-standard-2": 0.095,  "n1-standard-4": 0.19,
    "n1-standard-8": 0.38,    "n1-standard-16": 0.76,   "n1-standard-32": 1.52,
    "n2-standard-2": 0.0971,  "n2-standard-4": 0.1942,  "n2-standard-8": 0.3885,
    "n2-standard-16": 0.7769, "n2-standard-32": 1.5539,
    "e2-standard-2": 0.067,   "e2-standard-4": 0.134,   "e2-standard-8": 0.268,
    "e2-standard-16": 0.536,
}
_DISK_GB_PRICE  = 0.04 / 730     # $0.04/GB/month → per hour, × 730 = monthly
_HOURS_PER_MONTH = 730


def get_tag_costs(
    service_account_json: str,
    project_id: str,
    tag_key: str,
) -> TagCostBreakdown:
    creds = service_account.Credentials.from_service_account_info(
        json.loads(service_account_json),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    compute = discovery.build("compute", "v1", credentials=creds, cache_discovery=False)
    session = AuthorizedSession(creds)

    end   = date.today()
    start = end - timedelta(days=30)

    # Enumerate instances with their labels and estimated cost
    resource_costs: list[tuple[dict[str, str], float]] = []  # (labels, monthly_usd)
    total_cost = 0.0

    try:
        agg = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in agg.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") != "RUNNING":
                    continue
                machine = inst.get("machineType", "").split("/")[-1]
                labels  = inst.get("labels", {})
                cost    = _estimate_instance_monthly(machine)
                resource_costs.append((labels, cost))
                total_cost += cost
    except Exception as exc:
        logger.warning("[tag_costs:gcp] instance enumeration: %s", exc)

    # Enumerate disks with labels
    try:
        disks_agg = compute.disks().aggregatedList(project=project_id).execute()
        for zone_data in disks_agg.get("items", {}).values():
            for disk in zone_data.get("disks", []):
                size_gb = int(disk.get("sizeGb", 0) or 0)
                labels  = disk.get("labels", {})
                cost    = round(size_gb * 0.04, 2)  # $0.04/GB/month SSD
                resource_costs.append((labels, cost))
                total_cost += cost
    except Exception as exc:
        logger.warning("[tag_costs:gcp] disk enumeration: %s", exc)

    # Try Cloud Asset Inventory for broader resource coverage (non-fatal)
    try:
        asset_resources = _list_assets_with_labels(session, project_id)
        for labels, cost in asset_resources:
            resource_costs.append((labels, cost))
            total_cost += cost
    except Exception as exc:
        logger.debug("[tag_costs:gcp] asset inventory: %s", exc)

    total_cost = round(total_cost, 2)

    # Aggregate cost by label value for the requested key
    by_value: dict[str, float] = {}
    untagged = 0.0

    normalized_key = tag_key.lower()
    for labels, cost in resource_costs:
        val = labels.get(normalized_key, "").strip()
        if val:
            by_value[val] = by_value.get(val, 0.0) + cost
        else:
            untagged += cost

    result_entries = [
        TagCostEntry(
            tag_value=v,
            cost_usd=round(c, 2),
            percentage=round(c / total_cost * 100, 1) if total_cost > 0 else 0.0,
        )
        for v, c in sorted(by_value.items(), key=lambda x: x[1], reverse=True)
    ]

    return TagCostBreakdown(
        tag_key=tag_key,
        period_start=str(start),
        period_end=str(end),
        total_cost_usd=total_cost,
        entries=result_entries,
        untagged_cost_usd=round(untagged, 2),
    )


def _estimate_instance_monthly(machine_type: str) -> float:
    hr = _MACHINE_PRICES.get(machine_type)
    if hr:
        return round(hr * _HOURS_PER_MONTH, 2)
    # Fallback: parse vCPU count and use $0.048/vCPU/hr (n1-standard baseline)
    parts = machine_type.rsplit("-", 1)
    if len(parts) == 2:
        try:
            vcpus = int(parts[1])
            return round(vcpus * 0.048 * _HOURS_PER_MONTH, 2)
        except ValueError:
            pass
    return 0.0


def _list_assets_with_labels(
    session: AuthorizedSession, project_id: str
) -> list[tuple[dict[str, str], float]]:
    """Query Cloud Asset Inventory for additional resource types with labels."""
    results: list[tuple[dict[str, str], float]] = []
    url = f"{_ASSET_BASE}/projects/{project_id}/assets"
    params: dict | None = {
        "assetTypes": ",".join([
            "storage.googleapis.com/Bucket",
            "run.googleapis.com/Service",
            "container.googleapis.com/Cluster",
        ]),
        "contentType": "RESOURCE",
        "pageSize": "500",
    }

    while True:
        r = session.get(url, params=params, timeout=30)
        if r.status_code in (403, 404):
            break
        r.raise_for_status()
        body = r.json()

        for asset in body.get("assets", []):
            resource = asset.get("resource", {})
            data     = resource.get("data", {})
            labels   = data.get("labels") or data.get("metadata", {}).get("labels") or {}
            results.append((labels, 0.0))  # cost estimation for these types is impractical without BigQuery

        next_token = body.get("nextPageToken")
        if not next_token:
            break
        params = {"pageToken": next_token}

    return results
