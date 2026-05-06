from __future__ import annotations

import json
import logging

from google.oauth2 import service_account
from googleapiclient import discovery

logger = logging.getLogger(__name__)

# Monthly costs (on-demand, us-central1) — same table as rightsizing module
_MACHINE_PRICES: dict[str, float] = {
    "n1-standard-1": 34.67,  "n1-standard-2": 69.35,   "n1-standard-4": 138.70,
    "n1-standard-8": 277.41, "n1-standard-16": 554.81,  "n1-standard-32": 1109.62,
    "n2-standard-2": 70.88,  "n2-standard-4": 141.77,   "n2-standard-8": 283.55,
    "n2-standard-16": 567.09,"n2-standard-32": 1134.19,
    "e2-standard-2": 48.91,  "e2-standard-4": 97.82,    "e2-standard-8": 195.64,
    "e2-standard-16": 391.28,"e2-standard-32": 782.56,
    "n2-highmem-2": 95.63,   "n2-highmem-4": 191.26,    "n2-highmem-8": 382.52,
    "c2-standard-4": 152.57, "c2-standard-8": 305.14,   "c2-standard-16": 609.55,
}
_VCPU_FALLBACK_MONTHLY = 35.0   # $/vCPU/month
_DISK_STD_PER_GB       = 0.04   # $/GB/month (standard persistent disk)
_DISK_SSD_PER_GB       = 0.17   # $/GB/month (SSD persistent disk)


def get_resource_costs(
    service_account_json: str,
    project_id: str,
) -> dict[str, float]:
    """
    Estimate monthly cost per GCP resource using pricing tables.

    GCP has no per-resource billing API without BigQuery export, so costs are
    estimated from machine type and disk size using public on-demand pricing.
    Indexed by selfLink (lowercase) so pool assignments match.
    """
    creds = service_account.Credentials.from_service_account_info(
        json.loads(service_account_json),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    compute = discovery.build("compute", "v1", credentials=creds, cache_discovery=False)

    costs: dict[str, float] = {}

    # Running compute instances
    try:
        agg = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in agg.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") != "RUNNING":
                    continue
                machine = inst.get("machineType", "").split("/")[-1]
                monthly = _estimate_machine_monthly(machine)
                if monthly > 0:
                    self_link = inst.get("selfLink", "")
                    inst_id   = str(inst.get("id", ""))
                    if self_link:
                        costs[self_link.lower()] = monthly
                    if inst_id:
                        costs[inst_id] = monthly
    except Exception as exc:
        logger.warning("[billing:gcp] instance enumeration: %s", exc)

    # Persistent disks
    try:
        disks_agg = compute.disks().aggregatedList(project=project_id).execute()
        for zone_data in disks_agg.get("items", {}).values():
            for disk in zone_data.get("disks", []):
                size_gb = int(disk.get("sizeGb", 0) or 0)
                disk_type = disk.get("type", "").lower()
                rate    = _DISK_SSD_PER_GB if "ssd" in disk_type else _DISK_STD_PER_GB
                monthly = round(size_gb * rate, 2)
                if monthly > 0:
                    self_link = disk.get("selfLink", "")
                    if self_link:
                        costs[self_link.lower()] = monthly
    except Exception as exc:
        logger.warning("[billing:gcp] disk enumeration: %s", exc)

    return costs


def _estimate_machine_monthly(machine_type: str) -> float:
    mo = _MACHINE_PRICES.get(machine_type)
    if mo:
        return mo
    parts = machine_type.rsplit("-", 1)
    if len(parts) == 2:
        try:
            vcpus = int(parts[1])
            return round(vcpus * _VCPU_FALLBACK_MONTHLY, 2)
        except ValueError:
            pass
    return 0.0
