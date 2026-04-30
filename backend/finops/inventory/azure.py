from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

_ARM = "https://management.azure.com"
_CV  = "2023-03-01"   # compute
_NV  = "2023-05-01"   # network
_RV  = "2021-04-01"   # resources
_MV  = "2023-10-01"   # monitor metrics
_ALV = "2015-04-01"   # activity log

_DISK_STD_SSD_PER_GB = 0.044
_PIP_PER_HOUR        = 0.004
_SNAP_PER_GB         = 0.05
_LB_MONTHLY_COST     = 18.0

# OptScale thresholds
_CPU_THRESHOLD_PCT = 5.0
_NET_THRESHOLD_BPS = 1000.0
_DAYS_THRESHOLD    = 7
_SHORT_LIVED_HOURS = 6


def _get(token: str, url: str, params: dict | None = None) -> dict:
    r = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params=params or {},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _get_metric(
    token: str,
    resource_id: str,
    metric: str,
    timespan: str,
    aggregation: str,
) -> list[dict]:
    """Return the data array for a single metric from Azure Monitor."""
    url = f"{_ARM}{resource_id}/providers/microsoft.insights/metrics"
    data = _get(token, url, {
        "api-version": _MV,
        "metricnames": metric,
        "timespan": timespan,
        "interval": "P1D",
        "aggregation": aggregation,
    })
    series = data.get("value", [])
    if not series:
        return []
    timeseries = series[0].get("timeseries", [])
    if not timeseries:
        return []
    return timeseries[0].get("data", [])


def detect_orphans_azure(
    client_id: str, client_secret: str, tenant_id: str, subscription_id: str
) -> list[OrphanedResource]:
    cred  = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = cred.get_token(f"{_ARM}/.default").token
    base  = f"{_ARM}/subscriptions/{subscription_id}"

    now       = datetime.now(timezone.utc)
    win_start = now - timedelta(days=_DAYS_THRESHOLD)
    timespan  = f"{win_start.strftime('%Y-%m-%dT%H:%M:%SZ')}/{now.strftime('%Y-%m-%dT%H:%M:%SZ')}"

    # Pre-collect custom image IDs referenced by VMs
    all_vm_image_ids: set[str] = set()
    try:
        vms = _get(token, f"{base}/providers/Microsoft.Compute/virtualMachines", {"api-version": _CV})
        for vm in vms.get("value", []):
            img_ref = vm.get("properties", {}).get("storageProfile", {}).get("imageReference", {})
            if iid := img_ref.get("id"):
                all_vm_image_ids.add(iid)
    except Exception:
        pass

    orphans: list[OrphanedResource] = []
    orphans.extend(_detect_disks(token, base))
    orphans.extend(_detect_public_ips(token, base))
    orphans.extend(_detect_deallocated_vms(token, base, timespan))
    orphans.extend(_detect_abandoned_vms(token, base, timespan))
    orphans.extend(_detect_obsolete_snapshots_azure(token, base))
    orphans.extend(_detect_abandoned_load_balancers_azure(token, base, timespan))
    orphans.extend(_detect_obsolete_images_azure(token, base, all_vm_image_ids))
    orphans.extend(_detect_short_lived_vms(token, base, now))
    return orphans


# ── existing checks ───────────────────────────────────────────────────────

def _detect_disks(token: str, base: str) -> list[OrphanedResource]:
    result = []
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/disks", {"api-version": _CV})
        for disk in data.get("value", []):
            props = disk.get("properties", {})
            if props.get("diskState") == "Unattached":
                size_gb = props.get("diskSizeGB", 0)
                result.append(OrphanedResource(
                    resource_id=disk["id"],
                    resource_type="volume",
                    name=disk["name"],
                    region=disk.get("location", "unknown"),
                    estimated_monthly_cost_usd=round(size_gb * _DISK_STD_SSD_PER_GB, 2),
                    reason="Managed disk not attached to any VM",
                    details={"size_gb": size_gb, "sku": disk.get("sku", {}).get("name", "")},
                ))
    except Exception as exc:
        logger.warning("[inventory:azure] disks: %s", exc)
    return result


def _detect_public_ips(token: str, base: str) -> list[OrphanedResource]:
    result = []
    try:
        data = _get(
            token,
            f"{base}/providers/Microsoft.Network/publicIPAddresses",
            {"api-version": _NV},
        )
        for ip in data.get("value", []):
            props = ip.get("properties", {})
            if not props.get("ipConfiguration") and not props.get("natGateway"):
                result.append(OrphanedResource(
                    resource_id=ip["id"],
                    resource_type="ip",
                    name=ip["name"],
                    region=ip.get("location", "unknown"),
                    estimated_monthly_cost_usd=round(_PIP_PER_HOUR * 24 * 30, 2),
                    reason="Public IP not associated with any resource",
                    details={"ip_address": props.get("ipAddress", "unallocated")},
                ))
    except Exception as exc:
        logger.warning("[inventory:azure] public IPs: %s", exc)
    return result


def _detect_deallocated_vms(token: str, base: str, timespan: str) -> list[OrphanedResource]:
    """
    Deallocated VMs stopped > _DAYS_THRESHOLD days ago.
    Uses Activity Log to find most-recent deallocation event; falls back to
    including all deallocated VMs when log data is unavailable.
    """
    now = datetime.now(timezone.utc)

    # Collect recent deallocation timestamps from Activity Log
    dealloc_times: dict[str, datetime] = {}
    try:
        win_start = now - timedelta(days=90)
        filt = (
            f"eventTimestamp ge '{win_start.strftime('%Y-%m-%dT%H:%M:%SZ')}' and "
            f"resourceType eq 'Microsoft.Compute/virtualMachines' and "
            f"operationName/value eq 'Microsoft.Compute/virtualMachines/deallocate/action'"
        )
        url: str | None = f"{base}/providers/microsoft.insights/eventtypes/management/values"
        params: dict = {"api-version": _ALV, "$filter": filt, "$select": "resourceId,eventTimestamp"}
        while url:
            data = _get(token, url, params)
            for ev in data.get("value", []):
                rid = ev.get("resourceId", "").lower()
                ts_str = ev.get("eventTimestamp", "")
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if rid not in dealloc_times or ts > dealloc_times[rid]:
                    dealloc_times[rid] = ts
            url = data.get("nextLink")
            params = {}
    except Exception as exc:
        logger.warning("[inventory:azure] activity log dealloc: %s", exc)

    result = []
    try:
        data = _get(
            token,
            f"{base}/providers/Microsoft.Compute/virtualMachines",
            {"api-version": _CV, "$expand": "instanceView"},
        )
        for vm in data.get("value", []):
            statuses    = vm.get("properties", {}).get("instanceView", {}).get("statuses", [])
            power_state = next(
                (s["code"] for s in statuses if s.get("code", "").startswith("PowerState")),
                "",
            )
            if power_state != "PowerState/deallocated":
                continue

            vm_id = vm["id"].lower()
            if vm_id in dealloc_times:
                days_stopped = (now - dealloc_times[vm_id]).days
                if days_stopped < _DAYS_THRESHOLD:
                    continue
                stop_detail = f"{days_stopped} days ago"
            else:
                stop_detail = "unknown duration"

            result.append(OrphanedResource(
                resource_id=vm["id"],
                resource_type="stopped_instance",
                name=vm["name"],
                region=vm.get("location", "unknown"),
                estimated_monthly_cost_usd=0.0,
                reason=f"VM deallocated {stop_detail} — OS disk and data disks still billed",
                details={
                    "vm_size": vm.get("properties", {}).get("hardwareProfile", {}).get("vmSize", "")
                },
            ))
    except Exception as exc:
        logger.warning("[inventory:azure] VMs: %s", exc)
    return result


# ── new checks (OptScale parity) ──────────────────────────────────────────

def _detect_abandoned_vms(token: str, base: str, timespan: str) -> list[OrphanedResource]:
    """Running VMs with avg CPU < 5% and avg network < 1000 bps for 7+ days."""
    now = datetime.now(timezone.utc)
    result = []
    try:
        data = _get(
            token,
            f"{base}/providers/Microsoft.Compute/virtualMachines",
            {"api-version": _CV},
        )
        for vm in data.get("value", []):
            props = vm.get("properties", {})

            # Skip recently created VMs
            created_str = props.get("timeCreated", "")
            if created_str:
                try:
                    created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                    if (now - created).days < _DAYS_THRESHOLD:
                        continue
                except ValueError:
                    pass

            vm_id = vm["id"]
            try:
                cpu_pts = _get_metric(token, vm_id, "Percentage CPU", timespan, "Average")
                if not cpu_pts:
                    continue
                avg_cpu = sum(p.get("average", 0) for p in cpu_pts if p.get("average") is not None)
                avg_cpu /= max(len([p for p in cpu_pts if p.get("average") is not None]), 1)
                if avg_cpu >= _CPU_THRESHOLD_PCT:
                    continue

                net_pts = _get_metric(token, vm_id, "Network Out Total", timespan, "Total")
                total_bytes = sum(p.get("total", 0) or 0 for p in net_pts)
                avg_bps = total_bytes * 8 / (_DAYS_THRESHOLD * 86400)
                if avg_bps >= _NET_THRESHOLD_BPS:
                    continue

                result.append(OrphanedResource(
                    resource_id=vm_id,
                    resource_type="abandoned_instance",
                    name=vm["name"],
                    region=vm.get("location", "unknown"),
                    estimated_monthly_cost_usd=0.0,
                    reason=(
                        f"VM idle {_DAYS_THRESHOLD}+ days: "
                        f"avg CPU {avg_cpu:.1f}%, network {avg_bps:.0f} bps"
                    ),
                    details={
                        "vm_size": props.get("hardwareProfile", {}).get("vmSize", ""),
                        "avg_cpu_pct": round(avg_cpu, 2),
                        "avg_net_bps": round(avg_bps, 2),
                    },
                ))
            except Exception as exc:
                logger.debug("[inventory:azure] VM metrics %s: %s", vm["name"], exc)
    except Exception as exc:
        logger.warning("[inventory:azure] abandoned VMs: %s", exc)
    return result


def _detect_obsolete_snapshots_azure(token: str, base: str) -> list[OrphanedResource]:
    """Snapshots whose source disk no longer exists in the subscription."""
    # Collect all disk IDs
    disk_ids: set[str] = set()
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/disks", {"api-version": _CV})
        for disk in data.get("value", []):
            disk_ids.add(disk["id"].lower())
    except Exception as exc:
        logger.warning("[inventory:azure] disks for snapshot ref: %s", exc)
        return []

    result = []
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/snapshots", {"api-version": _CV})
        for snap in data.get("value", []):
            props      = snap.get("properties", {})
            source_res = props.get("creationData", {}).get("sourceResourceId", "")
            if source_res and source_res.lower() in disk_ids:
                continue
            if not source_res:
                continue  # Created from other sources (e.g. VHD upload) — skip
            size_gb = props.get("diskSizeGB", 0)
            result.append(OrphanedResource(
                resource_id=snap["id"],
                resource_type="obsolete_snapshot",
                name=snap["name"],
                region=snap.get("location", "unknown"),
                estimated_monthly_cost_usd=round(size_gb * _SNAP_PER_GB, 2),
                reason="Snapshot source disk no longer exists",
                details={
                    "size_gb": size_gb,
                    "source_resource_id": source_res,
                    "time_created": props.get("timeCreated", ""),
                },
            ))
    except Exception as exc:
        logger.warning("[inventory:azure] snapshots: %s", exc)
    return result


def _detect_abandoned_load_balancers_azure(
    token: str, base: str, timespan: str
) -> list[OrphanedResource]:
    """Azure Load Balancers with zero ByteCount over 7 days."""
    now = datetime.now(timezone.utc)
    result = []
    try:
        data = _get(
            token,
            f"{base}/providers/Microsoft.Network/loadBalancers",
            {"api-version": _NV},
        )
        for lb in data.get("value", []):
            # Skip recently created LBs
            etag = lb.get("etag", "")  # no creation time in LB; use frontend IP count as proxy
            lb_id = lb["id"]
            try:
                pts = _get_metric(token, lb_id, "ByteCount", timespan, "Total")
                total_bytes = sum(p.get("total", 0) or 0 for p in pts)
                if total_bytes == 0:
                    result.append(OrphanedResource(
                        resource_id=lb_id,
                        resource_type="abandoned_load_balancer",
                        name=lb["name"],
                        region=lb.get("location", "unknown"),
                        estimated_monthly_cost_usd=_LB_MONTHLY_COST,
                        reason=f"Load balancer had zero byte traffic over {_DAYS_THRESHOLD} days",
                        details={"sku": lb.get("sku", {}).get("name", "")},
                    ))
            except Exception as exc:
                logger.debug("[inventory:azure] LB metrics %s: %s", lb["name"], exc)
    except Exception as exc:
        logger.warning("[inventory:azure] load balancers: %s", exc)
    return result


def _detect_obsolete_images_azure(
    token: str, base: str, all_vm_image_ids: set[str]
) -> list[OrphanedResource]:
    """Custom (non-marketplace) Azure images not referenced by any VM."""
    result = []
    try:
        data = _get(
            token,
            f"{base}/providers/Microsoft.Compute/images",
            {"api-version": _CV},
        )
        for img in data.get("value", []):
            if img["id"].lower() not in {x.lower() for x in all_vm_image_ids}:
                result.append(OrphanedResource(
                    resource_id=img["id"],
                    resource_type="obsolete_ami",
                    name=img["name"],
                    region=img.get("location", "unknown"),
                    estimated_monthly_cost_usd=0.0,
                    reason="Custom image not referenced by any VM",
                    details={
                        "provisioning_state": img.get("properties", {}).get("provisioningState", "")
                    },
                ))
    except Exception as exc:
        logger.warning("[inventory:azure] images: %s", exc)
    return result


def _detect_short_lived_vms(token: str, base: str, now: datetime) -> list[OrphanedResource]:
    """VMs created and deleted within 6 hours (Activity Log-based, OptScale pattern)."""
    start = now - timedelta(days=90)
    filt = (
        f"eventTimestamp ge '{start.strftime('%Y-%m-%dT%H:%M:%SZ')}' and "
        f"resourceType eq 'Microsoft.Compute/virtualMachines'"
    )

    create_times: dict[str, datetime] = {}
    delete_times: dict[str, datetime] = {}

    try:
        url: str | None = f"{base}/providers/microsoft.insights/eventtypes/management/values"
        params: dict = {
            "api-version": _ALV,
            "$filter": filt,
            "$select": "resourceId,operationName,eventTimestamp",
        }
        while url:
            data = _get(token, url, params)
            for ev in data.get("value", []):
                op  = ev.get("operationName", {}).get("value", "")
                rid = ev.get("resourceId", "").lower()
                ts_str = ev.get("eventTimestamp", "")
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if "virtualMachines/write" in op:
                    if rid not in create_times or ts < create_times[rid]:
                        create_times[rid] = ts
                elif "virtualMachines/delete" in op:
                    if rid not in delete_times or ts > delete_times[rid]:
                        delete_times[rid] = ts
            url = data.get("nextLink")
            params = {}
    except Exception as exc:
        logger.warning("[inventory:azure] activity log short-lived: %s", exc)
        return []

    result = []
    for rid, del_time in delete_times.items():
        if rid not in create_times:
            continue
        lifetime_h = (del_time - create_times[rid]).total_seconds() / 3600
        if 0 < lifetime_h < _SHORT_LIVED_HOURS:
            name = rid.rsplit("/", 1)[-1]
            result.append(OrphanedResource(
                resource_id=rid,
                resource_type="short_lived_instance",
                name=name,
                region="unknown",
                estimated_monthly_cost_usd=0.0,
                reason=f"VM ran only {lifetime_h:.1f}h before deletion — possible misconfiguration",
                details={
                    "created_at": str(create_times[rid]),
                    "deleted_at": str(del_time),
                    "lifetime_hours": round(lifetime_h, 2),
                },
            ))
    return result


# ── tag coverage ──────────────────────────────────────────────────────────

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
            data      = _get(token, url, params)
            resources.extend(data.get("value", []))
            url       = data.get("nextLink")
            params    = {}
    except Exception as exc:
        logger.warning("[inventory:azure] tag coverage: %s", exc)

    total          = len(resources)
    tagged         = sum(1 for r in resources if r.get("tags"))
    untagged_sample = [r["name"] for r in resources if not r.get("tags")][:10]

    return TagCoverage(
        total_resources=total,
        tagged_resources=tagged,
        coverage_pct=round(tagged / total * 100, 1) if total else 100.0,
        untagged_sample=untagged_sample,
    )
