from __future__ import annotations

import logging
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import DiscoveredResource, OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

_ARM = "https://management.azure.com"
_CV_VM  = "2023-07-01"   # compute - virtual machines / images
_CV_DISK = "2023-10-02"  # compute - disks / snapshots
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
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def _activity_log_url(base_url: str, filt: str, select: str) -> str:
    """
    Build an Activity Log URL with literal '$filter'/'$select' parameter names.
    requests percent-encodes '$' → '%24', which the 2015-04-01 API rejects.
    Constructing the query string manually keeps the '$' unencoded.
    """
    qs = (
        f"api-version={_ALV}"
        f"&$filter={urllib.parse.quote(filt, safe='')}"
        f"&$select={urllib.parse.quote(select, safe='')}"
    )
    return f"{base_url}?{qs}"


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
        vms = _get(token, f"{base}/providers/Microsoft.Compute/virtualMachines", {"api-version": _CV_VM})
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
        data = _get(token, f"{base}/providers/Microsoft.Compute/disks", {"api-version": _CV_DISK})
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
            f"operationName eq 'Microsoft.Compute/virtualMachines/deallocate/action'"
        )
        base_log_url = f"{base}/providers/microsoft.insights/eventtypes/management/values"
        url: str | None = _activity_log_url(base_log_url, filt, "resourceId,eventTimestamp")
        while url:
            data = _get(token, url)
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
    except Exception as exc:
        logger.warning("[inventory:azure] activity log dealloc: %s", exc)

    result = []
    try:
        data = _get(
            token,
            f"{base}/providers/Microsoft.Compute/virtualMachines",
            {"api-version": _CV_VM, "$expand": "instanceView"},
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
            {"api-version": _CV_VM},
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
        data = _get(token, f"{base}/providers/Microsoft.Compute/disks", {"api-version": _CV_DISK})
        for disk in data.get("value", []):
            disk_ids.add(disk["id"].lower())
    except Exception as exc:
        logger.warning("[inventory:azure] disks for snapshot ref: %s", exc)
        return []

    result = []
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/snapshots", {"api-version": _CV_DISK})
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
            {"api-version": _CV_VM},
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
        f"resourceProvider eq 'Microsoft.Compute'"
    )

    create_times: dict[str, datetime] = {}
    delete_times: dict[str, datetime] = {}

    try:
        base_log_url = f"{base}/providers/microsoft.insights/eventtypes/management/values"
        url: str | None = _activity_log_url(
            base_log_url, filt, "resourceId,operationName,eventTimestamp"
        )
        while url:
            data = _get(token, url)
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


# ---------------------------------------------------------------------------
# Service-specific resource discovery (Komiser pattern).
#
# Calls each service's own REST endpoint instead of the generic
# /subscriptions/{id}/resources catch-all, which requires a broad
# Microsoft.Resources/subscriptions/resources/read permission that most
# service principals don't have.  Each tuple is:
#   (ARM provider/type path, our resource_type key, api-version)
# ---------------------------------------------------------------------------

_AZURE_SERVICES: list[tuple[str, str, str]] = [
    # Compute
    ("Microsoft.Compute/virtualMachines",           "virtual_machine",    "2023-07-01"),
    ("Microsoft.Compute/disks",                     "volume",             "2023-10-02"),
    ("Microsoft.Compute/snapshots",                 "snapshot",           "2023-10-02"),
    ("Microsoft.Compute/images",                    "other",              "2023-07-01"),
    # Storage
    ("Microsoft.Storage/storageAccounts",           "storage_account",    "2023-01-01"),
    # Security / Identity
    ("Microsoft.KeyVault/vaults",                   "key_vault",          "2023-07-01"),
    # Containers
    ("Microsoft.ContainerRegistry/registries",      "container_registry", "2023-07-01"),
    ("Microsoft.ContainerService/managedClusters",  "aks_cluster",        "2023-10-01"),
    # Web / Serverless
    ("Microsoft.Web/sites",                         "app_service",        "2022-09-01"),
    # Networking
    ("Microsoft.Network/loadBalancers",             "load_balancer",      "2023-09-01"),
    ("Microsoft.Network/applicationGateways",       "other",              "2023-09-01"),
    ("Microsoft.Network/azureFirewalls",            "other",              "2023-09-01"),
    ("Microsoft.Network/publicIPAddresses",         "other",              "2023-09-01"),
    ("Microsoft.Network/virtualNetworks",           "other",              "2023-09-01"),
    # Databases
    ("Microsoft.Sql/servers",                       "sql_database",       "2023-05-01-preview"),
    ("Microsoft.DBforPostgreSQL/flexibleServers",   "sql_database",       "2023-06-01-preview"),
    ("Microsoft.DBforMySQL/flexibleServers",        "sql_database",       "2023-10-01-preview"),
    ("Microsoft.DocumentDB/databaseAccounts",       "other",              "2023-11-15"),
    # Cache / Messaging
    ("Microsoft.Cache/redis",                       "other",              "2023-08-01"),
    ("Microsoft.ServiceBus/namespaces",             "other",              "2022-10-01-preview"),
    ("Microsoft.EventHub/namespaces",               "other",              "2023-01-01-preview"),
    # Analytics / AI
    ("Microsoft.CognitiveServices/accounts",        "other",              "2023-05-01"),
    ("Microsoft.MachineLearningServices/workspaces","other",              "2023-10-01"),
    # Monitoring
    ("Microsoft.Insights/components",               "other",              "2020-02-02"),
]


def _list_resource_groups(token: str, subscription_id: str) -> list[str]:
    """Return the names of every resource group the caller can see."""
    url: str | None = (
        f"{_ARM}/subscriptions/{subscription_id}/resourceGroups?api-version=2021-04-01"
    )
    names: list[str] = []
    while url:
        try:
            data = _get(token, url)
            names.extend(rg["name"] for rg in data.get("value", []))
            url = data.get("nextLink") or None
        except Exception as exc:
            logger.warning("[azure] list resource groups failed: %s", exc)
            break
    return names


def _paginate(token: str, url: str, arm_type: str) -> list[dict]:
    """Follow nextLink pagination and collect all items for a single URL."""
    items: list[dict] = []
    current: str | None = url
    while current:
        try:
            data   = _get(token, current)
            items.extend(data.get("value", []))
            current = data.get("nextLink") or None
        except Exception as exc:
            logger.warning("[azure] page %s failed: %s", arm_type, exc)
            break
    return items


def _list_azure_service(
    token: str,
    subscription_id: str,
    arm_type: str,
    api_version: str,
    resource_groups: list[str],
) -> list[dict]:
    """Return all resources for one ARM provider/type.

    Strategy (mirrors Komiser's LocalNetworkGateways approach):
    1. Try subscription-level listing — fast and sufficient when the service
       principal has Reader at subscription scope.
    2. If that returns nothing, fall back to per-resource-group listing —
       works when the SP only has access at RG scope (the common case for
       least-privilege service principals).
    """
    sub_url = (
        f"{_ARM}/subscriptions/{subscription_id}/providers/{arm_type}"
        f"?api-version={api_version}"
    )
    items = _paginate(token, sub_url, arm_type)

    if items:
        return items

    # Subscription-level returned empty — try per-resource-group
    for rg in resource_groups:
        rg_url = (
            f"{_ARM}/subscriptions/{subscription_id}"
            f"/resourceGroups/{rg}/providers/{arm_type}"
            f"?api-version={api_version}"
        )
        items.extend(_paginate(token, rg_url, arm_type))

    return items


def _generic_rg_resources(token: str, subscription_id: str, rg: str) -> list[dict]:
    """List every resource in a resource group via the generic ARM resources API.

    Requires only Microsoft.Resources/subscriptions/resourceGroups/resources/read,
    which is included in any built-in role on the resource group (Reader, Contributor,
    Key Vault Secrets User, AcrPull, etc.).
    """
    url = (
        f"{_ARM}/subscriptions/{subscription_id}"
        f"/resourceGroups/{rg}/resources?api-version=2021-04-01"
    )
    return _paginate(token, url, f"generic/{rg}")


_ARM_TYPE_MAP: dict[str, str] = {
    "microsoft.compute/virtualmachines":          "virtual_machine",
    "microsoft.compute/disks":                    "volume",
    "microsoft.compute/snapshots":                "snapshot",
    "microsoft.compute/images":                   "other",
    "microsoft.storage/storageaccounts":          "storage_account",
    "microsoft.keyvault/vaults":                  "key_vault",
    "microsoft.containerregistry/registries":     "container_registry",
    "microsoft.containerservice/managedclusters": "aks_cluster",
    "microsoft.web/sites":                        "app_service",
    "microsoft.network/loadbalancers":            "load_balancer",
    "microsoft.network/publicipaddresses":        "other",
    "microsoft.network/virtualnetworks":          "other",
    "microsoft.sql/servers":                      "sql_database",
    "microsoft.dbforpostgresql/flexibleservers":  "sql_database",
    "microsoft.dbformysql/flexibleservers":       "sql_database",
    "microsoft.documentdb/databaseaccounts":      "other",
    "microsoft.cache/redis":                      "other",
    "microsoft.servicebus/namespaces":            "other",
    "microsoft.eventhub/namespaces":              "other",
    "microsoft.insights/components":              "other",
    "microsoft.cognitiveservices/accounts":       "other",
    "microsoft.machinelearningservices/workspaces": "other",
    "microsoft.network/applicationgateways":      "other",
    "microsoft.network/azurefirewalls":           "other",
}


def _arm_type_to_key(arm_type: str) -> str:
    return _ARM_TYPE_MAP.get(arm_type.lower(), "other")


def list_all_resources_azure(
    client_id: str, client_secret: str, tenant_id: str, subscription_id: str
) -> list[DiscoveredResource]:
    """Return every discoverable resource in the subscription.

    Discovery strategy (each layer is tried; stops at the first that finds anything):

    1. Subscription-level generic listing  — /subscriptions/{id}/resources
       Needs: Reader at subscription scope.

    2. Per-resource-group generic listing  — /resourceGroups/{rg}/resources
       Needs: Reader (or any built-in role) on the resource group.
       This covers service principals that only have Key Vault Secrets User /
       AcrPull / Contributor on individual resource groups.

    3. Per-service per-resource-group listing  — /resourceGroups/{rg}/providers/{type}
       Needs: per-service read permission (Microsoft.KeyVault/vaults/read, etc.).
       Last resort; covers least-privileged SPs with service-specific roles.
    """
    cred  = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = cred.get_token("https://management.azure.com/.default").token

    # ── Layer 1: subscription-level generic listing ──────────────────────────
    logger.info("[azure] trying subscription-level resource listing…")
    raw: list[dict] = _paginate(
        token,
        f"{_ARM}/subscriptions/{subscription_id}/resources?api-version=2021-04-01",
        "sub/resources",
    )
    if raw:
        logger.info("[azure] subscription-level listing returned %d item(s)", len(raw))

    # ── Layer 2: per-RG generic listing (fallback) ───────────────────────────
    resource_groups = _list_resource_groups(token, subscription_id)
    logger.info("[azure] found %d resource group(s): %s", len(resource_groups), resource_groups)

    if not raw and resource_groups:
        logger.info("[azure] subscription-level empty — trying per-RG generic listing…")
        for rg in resource_groups:
            rg_items = _generic_rg_resources(token, subscription_id, rg)
            logger.info("[azure] RG '%s' generic listing → %d item(s)", rg, len(rg_items))
            raw.extend(rg_items)

    # ── Layer 3: per-service per-RG (last resort) ────────────────────────────
    if not raw and resource_groups:
        logger.info("[azure] generic listing empty — trying per-service per-RG listing…")
        for arm_type, _type_key, api_version in _AZURE_SERVICES:
            svc_items = _list_azure_service(
                token, subscription_id, arm_type, api_version, resource_groups
            )
            if svc_items:
                logger.info("[azure] %s → %d item(s)", arm_type, len(svc_items))
            raw.extend(svc_items)

    # ── Map raw ARM items → DiscoveredResource ───────────────────────────────
    discovered: list[DiscoveredResource] = []
    for item in raw:
        arm_type_str = item.get("type", "")
        type_key = _arm_type_to_key(arm_type_str) if arm_type_str else "other"
        discovered.append(DiscoveredResource(
            resource_id=item.get("id", ""),
            resource_type=type_key,
            name=item.get("name", ""),
            region=item.get("location", ""),
            tags={k: str(v) for k, v in (item.get("tags") or {}).items()},
            monthly_cost_usd=0.0,
        ))

    logger.info(
        "[azure] discovered %d resource(s) total in subscription %s",
        len(discovered), subscription_id,
    )
    if not discovered:
        logger.warning(
            "[azure] 0 resources found — the service principal may need Reader role "
            "on the subscription or resource groups, or at minimum "
            "Microsoft.Resources/subscriptions/resourceGroups/resources/read. "
            "Current resource groups visible: %s", resource_groups,
        )
    return discovered
