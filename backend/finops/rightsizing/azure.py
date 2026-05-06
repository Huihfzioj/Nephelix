from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import RightsizingRecommendation

logger = logging.getLogger(__name__)

_ARM             = "https://management.azure.com"
_CV              = "2023-03-01"
_MV              = "2023-10-01"
_RETAIL_PRICES   = "https://prices.azure.com/api/retail/prices"

_WINDOW_DAYS     = 14
_CPU_HIGH_CONF   = 10.0
_CPU_MED_CONF    = 40.0
_MEM_THRESHOLD   = 40.0
_HOURS_PER_MONTH = 730

# Azure VM family → ordered size tokens (smallest → largest)
_AZURE_SIZES: dict[str, list[str]] = {
    "Standard_B":   ["1s", "2s", "4ms", "8ms", "12ms", "16ms", "20ms"],
    "Standard_D":   ["2s_v5", "4s_v5", "8s_v5", "16s_v5", "32s_v5", "48s_v5", "64s_v5"],
    "Standard_D_v4": ["2s_v4", "4s_v4", "8s_v4", "16s_v4", "32s_v4", "48s_v4", "64s_v4"],
    "Standard_D_v3": ["2s_v3", "4s_v3", "8s_v3", "16s_v3", "32s_v3", "48s_v3", "64s_v3"],
    "Standard_E":   ["2s_v5", "4s_v5", "8s_v5", "16s_v5", "32s_v5", "48s_v5", "64s_v5", "96s_v5"],
    "Standard_E_v4": ["2s_v4", "4s_v4", "8s_v4", "16s_v4", "32s_v4", "48s_v4", "64s_v4"],
    "Standard_F":   ["2s_v2", "4s_v2", "8s_v2", "16s_v2", "32s_v2", "48s_v2", "64s_v2", "72s_v2"],
}

# Generation upgrade hints: old SKU prefix → newer prefix
_GEN_UPGRADES: dict[str, str] = {
    "Standard_D2s_v3": "Standard_D2s_v5",
    "Standard_D4s_v3": "Standard_D4s_v5",
    "Standard_D8s_v3": "Standard_D8s_v5",
    "Standard_D16s_v3": "Standard_D16s_v5",
    "Standard_D32s_v3": "Standard_D32s_v5",
    "Standard_E2s_v3": "Standard_E2s_v5",
    "Standard_E4s_v3": "Standard_E4s_v5",
    "Standard_E8s_v3": "Standard_E8s_v5",
    "Standard_E16s_v3": "Standard_E16s_v5",
    "Standard_F2s": "Standard_F2s_v2",
    "Standard_F4s": "Standard_F4s_v2",
    "Standard_F8s": "Standard_F8s_v2",
    "Standard_F16s": "Standard_F16s_v2",
}


def rightsize_azure(
    client_id: str, client_secret: str, tenant_id: str, subscription_id: str
) -> list[RightsizingRecommendation]:
    cred  = ClientSecretCredential(tenant_id, client_id, client_secret)
    token = cred.get_token(f"{_ARM}/.default").token
    base  = f"{_ARM}/subscriptions/{subscription_id}"

    now       = datetime.now(timezone.utc)
    win_start = now - timedelta(days=_WINDOW_DAYS)
    timespan  = f"{win_start.strftime('%Y-%m-%dT%H:%M:%SZ')}/{now.strftime('%Y-%m-%dT%H:%M:%SZ')}"

    # Monitor-based analysis (CPU/memory metrics)
    monitor_recs: list[RightsizingRecommendation] = []
    try:
        data = _get(token, f"{base}/providers/Microsoft.Compute/virtualMachines", {"api-version": _CV})
        for vm in data.get("value", []):
            rec = _analyze_vm(token, vm, timespan, subscription_id)
            if rec:
                monitor_recs.append(rec)
    except Exception as exc:
        logger.warning("[rightsizing:azure] VM list: %s", exc)

    # Azure Advisor Cost recommendations (Cloud Custodian pattern: query Advisor API directly)
    advisor_recs = _fetch_advisor_rightsizing(token, subscription_id)

    # Merge: per resource_id keep the recommendation with higher estimated savings
    merged: dict[str, RightsizingRecommendation] = {}
    for rec in monitor_recs + advisor_recs:
        key = rec.resource_id.lower()
        if key not in merged or rec.estimated_savings_usd > merged[key].estimated_savings_usd:
            merged[key] = rec

    results = sorted(merged.values(), key=lambda r: r.estimated_savings_usd, reverse=True)
    return results


def _fetch_advisor_rightsizing(token: str, subscription_id: str) -> list[RightsizingRecommendation]:
    """Query Azure Advisor Cost recommendations for VM rightsizing.

    Azure Advisor applies its own ML analysis across CPU, memory, network, and disk —
    more comprehensive than manual metric thresholds. Inspired by Cloud Custodian's
    azure.advisor-recommendation resource (c7n_azure/resources/advisor.py).
    """
    results: list[RightsizingRecommendation] = []
    url = f"{_ARM}/subscriptions/{subscription_id}/providers/Microsoft.Advisor/recommendations"
    params: dict | None = {"api-version": "2023-01-01", "$filter": "Category eq 'Cost'"}

    while url:
        try:
            r = requests.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                timeout=30,
            )
            r.raise_for_status()
            body = r.json()
        except Exception as exc:
            logger.warning("[rightsizing:azure:advisor] fetch failed: %s", exc)
            break

        for rec in body.get("value", []):
            props    = rec.get("properties", {})
            if props.get("impactedField") != "Microsoft.Compute/virtualMachines":
                continue

            extended    = props.get("extendedProperties", {})
            current_sku = extended.get("currentSku", "")
            target_sku  = extended.get("targetSku", "")
            if not current_sku or not target_sku:
                continue

            resource_id = props.get("resourceMetadata", {}).get("resourceId", "")
            vm_name     = props.get("impactedValue", resource_id.split("/")[-1] if resource_id else "unknown")
            region      = rec.get("location", "unknown")

            # Advisor reports annual savings; convert to monthly
            annual_savings  = float(extended.get("annualSavingsAmount", 0))
            monthly_savings = round(annual_savings / 12, 2)
            if monthly_savings <= 0:
                continue

            # Fetch live prices from Azure Retail Prices API for accurate monthly figures
            current_hr = _fetch_azure_price(current_sku, region)
            new_hr     = _fetch_azure_price(target_sku, region)
            if current_hr and new_hr:
                current_mo = round(current_hr * _HOURS_PER_MONTH, 2)
                new_mo     = round(new_hr     * _HOURS_PER_MONTH, 2)
                savings    = round(current_mo - new_mo, 2)
            else:
                # Fall back to Advisor's own savings estimate
                savings    = monthly_savings
                current_mo = 0.0
                new_mo     = 0.0

            if savings <= 0:
                continue

            impact     = props.get("impact", "Medium").lower()
            confidence = "high" if impact == "high" else "medium"
            cpu_pct    = float(extended.get("MaxCpuP95", 0))

            results.append(RightsizingRecommendation(
                resource_id=resource_id,
                resource_type="azure_vm",
                name=vm_name,
                region=region,
                current_type=current_sku,
                recommended_type=target_sku,
                current_monthly_cost_usd=current_mo,
                estimated_monthly_cost_usd=new_mo,
                estimated_savings_usd=savings,
                avg_cpu_pct=cpu_pct,
                avg_memory_pct=None,
                confidence=confidence,
                reason=(
                    f"Azure Advisor: underutilized VM (p95 CPU {cpu_pct:.1f}%). "
                    f"Resize {current_sku} → {target_sku}."
                ),
            ))

        # Follow pagination
        url    = body.get("nextLink")
        params = None  # nextLink already contains all query params

    return results


def _analyze_vm(
    token: str, vm: dict, timespan: str, subscription_id: str
) -> RightsizingRecommendation | None:
    vm_id   = vm["id"]
    vm_name = vm["name"]
    region  = vm.get("location", "unknown")
    props   = vm.get("properties", {})
    vm_size = props.get("hardwareProfile", {}).get("vmSize", "")
    if not vm_size:
        return None

    # Fetch CPU metrics
    try:
        cpu_pts = _get_metric(token, vm_id, "Percentage CPU", timespan, "Average")
        if not cpu_pts:
            return None
        valids  = [p.get("average", 0) for p in cpu_pts if p.get("average") is not None]
        if not valids:
            return None
        avg_cpu = sum(valids) / len(valids)
    except Exception as exc:
        logger.debug("[rightsizing:azure] CPU metrics %s: %s", vm_name, exc)
        return None

    if avg_cpu >= _CPU_MED_CONF:
        return None

    # Memory: Available Memory Bytes
    avg_mem: float | None = None
    try:
        mem_pts = _get_metric(token, vm_id, "Available Memory Bytes", timespan, "Average")
        # Need total RAM to compute percentage — get from instance metadata via size SKU
        total_ram_gb = _get_vm_ram_gb(token, subscription_id, region, vm_size)
        if mem_pts and total_ram_gb:
            valids_m = [p.get("average", 0) for p in mem_pts if p.get("average") is not None]
            if valids_m:
                avg_free_gb = (sum(valids_m) / len(valids_m)) / 1e9
                avg_mem = round((1 - avg_free_gb / total_ram_gb) * 100, 1)
    except Exception:
        pass

    # Determine size recommendation
    confidence = "high" if avg_cpu < _CPU_HIGH_CONF else "medium"
    step = 2 if avg_cpu < _CPU_HIGH_CONF else 1
    rec_size = _next_smaller_azure(vm_size, step)
    if not rec_size:
        # Check generation upgrade even if no smaller size in same family
        return None

    current_price = _fetch_azure_price(vm_size, region)
    new_price     = _fetch_azure_price(rec_size, region)
    if current_price is None or new_price is None:
        return None

    current_mo = round(current_price * _HOURS_PER_MONTH, 2)
    new_mo     = round(new_price * _HOURS_PER_MONTH, 2)
    savings    = round(current_mo - new_mo, 2)
    if savings <= 0:
        return None

    mem_note = f", memory {avg_mem:.0f}%" if avg_mem is not None else ""
    return RightsizingRecommendation(
        resource_id=vm_id,
        resource_type="azure_vm",
        name=vm_name,
        region=region,
        current_type=vm_size,
        recommended_type=rec_size,
        current_monthly_cost_usd=current_mo,
        estimated_monthly_cost_usd=new_mo,
        estimated_savings_usd=savings,
        avg_cpu_pct=round(avg_cpu, 1),
        avg_memory_pct=avg_mem,
        confidence=confidence,
        reason=(
            f"VM underutilized over {_WINDOW_DAYS} days: "
            f"avg CPU {avg_cpu:.1f}%{mem_note}"
        ),
    )


def _next_smaller_azure(vm_size: str, step: int) -> str | None:
    """Find the next smaller Azure VM size within the same family."""
    for family, sizes in _AZURE_SIZES.items():
        for size_suffix in sizes:
            candidate = f"{family}{size_suffix}"
            if candidate == vm_size or f"{family}_{size_suffix}".replace("Standard_D_", "Standard_D") == vm_size:
                idx = sizes.index(size_suffix)
                new_idx = max(0, idx - step)
                if new_idx == idx:
                    return None
                new_suffix = sizes[new_idx]
                return f"{family}{new_suffix}"
    # Simpler numeric matching for standard patterns like Standard_D4s_v5
    import re
    m = re.match(r"(Standard_[A-Z]+)(\d+)(.*)", vm_size)
    if m:
        prefix, num_str, suffix = m.groups()
        num = int(num_str)
        sizes_in_family = [2, 4, 8, 16, 32, 48, 64, 96]
        if num in sizes_in_family:
            idx = sizes_in_family.index(num)
            new_idx = max(0, idx - step)
            if new_idx < idx:
                return f"{prefix}{sizes_in_family[new_idx]}{suffix}"
    return None


def _fetch_azure_price(sku: str, region: str) -> float | None:
    """Fetch on-demand price from Azure Retail Prices API (no auth needed)."""
    # Map region location to armRegionName
    region_map = {
        "eastus": "eastus", "eastus2": "eastus2",
        "westus": "westus", "westus2": "westus2",
        "northeurope": "northeurope", "westeurope": "westeurope",
        "uksouth": "uksouth", "ukwest": "ukwest",
        "southeastasia": "southeastasia", "eastasia": "eastasia",
        "japaneast": "japaneast", "australiaeast": "australiaeast",
        "centralus": "centralus", "southcentralus": "southcentralus",
    }
    arm_region = region_map.get(region.lower(), region.lower())
    try:
        r = requests.get(
            _RETAIL_PRICES,
            params={
                "api-version": "2023-01-01-preview",
                "$filter": (
                    f"serviceName eq 'Virtual Machines' and priceType eq 'Consumption' "
                    f"and armSkuName eq '{sku}' and armRegionName eq '{arm_region}'"
                ),
            },
            timeout=10,
        )
        r.raise_for_status()
        items = r.json().get("Items", [])
        # Pick Linux on-demand price (no Windows, no Spot)
        for item in items:
            if "Windows" not in item.get("skuName", "") and item.get("type", "") != "DevTest":
                return item.get("retailPrice")
    except Exception as exc:
        logger.debug("[rightsizing:azure] price fetch %s: %s", sku, exc)
    return None


def _get_vm_ram_gb(token: str, subscription_id: str, region: str, vm_size: str) -> float | None:
    """Fetch RAM GB for a VM size from the Compute SKUs API."""
    try:
        url = f"{_ARM}/subscriptions/{subscription_id}/providers/Microsoft.Compute/skus"
        data = _get(token, url, {"api-version": "2021-07-01", "$filter": f"location eq '{region}'"})
        for sku in data.get("value", []):
            if sku.get("name") == vm_size and sku.get("resourceType") == "virtualMachines":
                for cap in sku.get("capabilities", []):
                    if cap.get("name") == "MemoryGB":
                        return float(cap["value"])
    except Exception:
        pass
    return None


def _get_metric(token: str, resource_id: str, metric: str, timespan: str, agg: str) -> list[dict]:
    url  = f"{_ARM}{resource_id}/providers/microsoft.insights/metrics"
    data = _get(token, url, {
        "api-version": _MV,
        "metricnames": metric,
        "timespan": timespan,
        "interval": "P1D",
        "aggregation": agg,
    })
    series = data.get("value", [])
    if not series:
        return []
    ts = series[0].get("timeseries", [])
    return ts[0].get("data", []) if ts else []


def _get(token: str, url: str, params: dict | None = None) -> dict:
    r = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params=params or {},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()
