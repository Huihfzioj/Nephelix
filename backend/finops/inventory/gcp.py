from __future__ import annotations

import json
import logging

from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

_DISK_STD_PER_GB = 0.04    # pd-standard $/GB/month
_STATIC_IP_HOURLY = 0.01   # unused static IP


def _build_compute(service_account_json: str):
    creds = service_account.Credentials.from_service_account_info(
        json.loads(service_account_json),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    return discovery.build("compute", "v1", credentials=creds, cache_discovery=False)


def detect_orphans_gcp(service_account_json: str, project_id: str) -> list[OrphanedResource]:
    compute = _build_compute(service_account_json)
    orphans: list[OrphanedResource] = []

    # ── unattached persistent disks ───────────────────────────────────────
    try:
        result = compute.disks().aggregatedList(project=project_id).execute()
        for zone_data in result.get("items", {}).values():
            for disk in zone_data.get("disks", []):
                if not disk.get("users"):
                    size_gb = int(disk.get("sizeGb", 0))
                    monthly = round(size_gb * _DISK_STD_PER_GB, 2)
                    zone    = disk.get("zone", "").split("/")[-1]
                    orphans.append(OrphanedResource(
                        resource_id=disk["selfLink"],
                        resource_type="volume",
                        name=disk["name"],
                        region=zone,
                        estimated_monthly_cost_usd=monthly,
                        reason="Persistent disk not attached to any instance",
                        details={
                            "size_gb": size_gb,
                            "disk_type": disk.get("type", "").split("/")[-1],
                        },
                    ))
    except Exception as exc:
        logger.warning("[inventory:gcp] disks: %s", exc)

    # ── unused static IPs ─────────────────────────────────────────────────
    try:
        result = compute.addresses().aggregatedList(project=project_id).execute()
        for region_data in result.get("items", {}).values():
            for addr in region_data.get("addresses", []):
                if addr.get("status") == "RESERVED":
                    monthly = round(_STATIC_IP_HOURLY * 24 * 30, 2)
                    region  = addr.get("region", "").split("/")[-1]
                    orphans.append(OrphanedResource(
                        resource_id=addr["selfLink"],
                        resource_type="ip",
                        name=addr["name"],
                        region=region,
                        estimated_monthly_cost_usd=monthly,
                        reason="Static IP reserved but not attached to any resource",
                        details={"address": addr.get("address", "")},
                    ))
    except Exception as exc:
        logger.warning("[inventory:gcp] static IPs: %s", exc)

    # ── stopped (TERMINATED) instances ────────────────────────────────────
    try:
        result = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in result.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") == "TERMINATED":
                    zone = inst.get("zone", "").split("/")[-1]
                    orphans.append(OrphanedResource(
                        resource_id=inst["selfLink"],
                        resource_type="stopped_instance",
                        name=inst["name"],
                        region=zone,
                        estimated_monthly_cost_usd=0.0,
                        reason="Instance stopped — persistent disks are still billed",
                        details={
                            "machine_type": inst.get("machineType", "").split("/")[-1]
                        },
                    ))
    except Exception as exc:
        logger.warning("[inventory:gcp] stopped instances: %s", exc)

    return orphans


def get_tag_coverage_gcp(service_account_json: str, project_id: str) -> TagCoverage:
    compute = _build_compute(service_account_json)
    total   = 0
    tagged  = 0
    untagged_sample: list[str] = []

    try:
        result = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in result.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                total += 1
                if inst.get("labels"):
                    tagged += 1
                elif len(untagged_sample) < 10:
                    untagged_sample.append(inst["name"])
    except Exception as exc:
        logger.warning("[inventory:gcp] tag coverage: %s", exc)

    return TagCoverage(
        total_resources=total,
        tagged_resources=tagged,
        coverage_pct=round(tagged / total * 100, 1) if total else 100.0,
        untagged_sample=untagged_sample,
    )
