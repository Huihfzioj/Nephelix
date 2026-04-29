from __future__ import annotations

import logging

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

_ARM    = "https://management.azure.com"
_CV     = "2023-03-01"   # compute api-version
_NV     = "2023-05-01"   # network api-version
_RV     = "2021-04-01"   # resources api-version

# rough pricing
_DISK_STD_SSD_PER_GB = 0.044
_PIP_PER_HOUR        = 0.004


def _get(token: str, url: str, params: dict | None = None) -> dict:
    r = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params=params or {},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def detect_orphans_azure(
    client_id: str, client_secret: str, tenant_id: str, subscription_id: str
) -> list[OrphanedResource]:
    cred  = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = cred.get_token(f"{_ARM}/.default").token
    base  = f"{_ARM}/subscriptions/{subscription_id}"
    orphans: list[OrphanedResource] = []

    # ── unattached managed disks ──────────────────────────────────────────
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/disks",
                    {"api-version": _CV})
        for disk in data.get("value", []):
            props = disk.get("properties", {})
            if props.get("diskState") == "Unattached":
                size_gb = props.get("diskSizeGB", 0)
                monthly = round(size_gb * _DISK_STD_SSD_PER_GB, 2)
                orphans.append(OrphanedResource(
                    resource_id=disk["id"],
                    resource_type="volume",
                    name=disk["name"],
                    region=disk.get("location", "unknown"),
                    estimated_monthly_cost_usd=monthly,
                    reason="Managed disk not attached to any VM",
                    details={"size_gb": size_gb, "sku": disk.get("sku", {}).get("name", "")},
                ))
    except Exception as exc:
        logger.warning("[inventory:azure] disks: %s", exc)

    # ── unused public IPs ─────────────────────────────────────────────────
    try:
        data = _get(token, f"{base}/providers/Microsoft.Network/publicIPAddresses",
                    {"api-version": _NV})
        for ip in data.get("value", []):
            props = ip.get("properties", {})
            if not props.get("ipConfiguration") and not props.get("natGateway"):
                monthly = round(_PIP_PER_HOUR * 24 * 30, 2)
                orphans.append(OrphanedResource(
                    resource_id=ip["id"],
                    resource_type="ip",
                    name=ip["name"],
                    region=ip.get("location", "unknown"),
                    estimated_monthly_cost_usd=monthly,
                    reason="Public IP not associated with any resource",
                    details={"ip_address": props.get("ipAddress", "unallocated")},
                ))
    except Exception as exc:
        logger.warning("[inventory:azure] public IPs: %s", exc)

    # ── deallocated VMs (disk still billed) ───────────────────────────────
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/virtualMachines",
                    {"api-version": _CV, "$expand": "instanceView"})
        for vm in data.get("value", []):
            statuses    = vm.get("properties", {}).get("instanceView", {}).get("statuses", [])
            power_state = next(
                (s["code"] for s in statuses if s.get("code", "").startswith("PowerState")),
                "",
            )
            if power_state == "PowerState/deallocated":
                orphans.append(OrphanedResource(
                    resource_id=vm["id"],
                    resource_type="stopped_instance",
                    name=vm["name"],
                    region=vm.get("location", "unknown"),
                    estimated_monthly_cost_usd=0.0,
                    reason="VM deallocated — OS disk and data disks are still billed",
                    details={
                        "vm_size": vm.get("properties", {}).get("hardwareProfile", {}).get("vmSize", "")
                    },
                ))
    except Exception as exc:
        logger.warning("[inventory:azure] VMs: %s", exc)

    return orphans


def get_tag_coverage_azure(
    client_id: str, client_secret: str, tenant_id: str, subscription_id: str
) -> TagCoverage:
    cred  = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = cred.get_token(f"{_ARM}/.default").token
    base  = f"{_ARM}/subscriptions/{subscription_id}"

    resources: list[dict] = []
    url: str | None = f"{base}/resources"
    params: dict = {"api-version": _RV, "$top": "500"}

    try:
        while url:
            data   = _get(token, url, params)
            resources.extend(data.get("value", []))
            url    = data.get("nextLink")
            params = {}
    except Exception as exc:
        logger.warning("[inventory:azure] tag coverage: %s", exc)

    total   = len(resources)
    tagged  = sum(1 for r in resources if r.get("tags"))
    untagged_sample = [r["name"] for r in resources if not r.get("tags")][:10]

    return TagCoverage(
        total_resources=total,
        tagged_resources=tagged,
        coverage_pct=round(tagged / total * 100, 1) if total else 100.0,
        untagged_sample=untagged_sample,
    )
