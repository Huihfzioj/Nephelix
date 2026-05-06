from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import date, timedelta

import requests
from azure.identity import ClientSecretCredential

from backend.shared.schemas.finops import (
    CostRecommendation,
    GenerationUpgrade,
    OfferBreakdown,
    PaymentOptionDetail,
    RIBreakevenAnalysis,
    RICoverage,
    RIExpiry,
    RISPAnalysis,
    RIUtilization,
    SavingsPlanGap,
)

logger = logging.getLogger(__name__)

_ARM              = "https://management.azure.com"
_ARG              = f"{_ARM}/providers/Microsoft.ResourceGraph/resources?api-version=2021-03-01"
_PRICES_API       = "https://prices.azure.com/api/retail/prices?api-version=2023-01-01-preview"
_HOURS_PER_MONTH  = 730

# Azure Hybrid Benefit: Windows Server license ≈ $0.044/vCPU/hr (East US fallback)
_WIN_LICENSE_PER_VCPU_HR = 0.044

# Fallback RI discount rates (used only when Retail Prices API is unavailable)
_RI_1YR_FALLBACK = 0.32
_RI_3YR_FALLBACK = 0.47


def analyze_risp_azure(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
) -> RISPAnalysis:
    """
    Azure Reservation & Savings Plan analysis.

    Uses:
    - Azure Resource Graph for VM inventory (same source as FinOps Toolkit)
    - Azure Retail Prices API for actual per-meter reservation savings rates
    - Consumption API for existing reservation utilization (best-effort)
    - Advisor API for savings plan gap (best-effort)
    - Capacity API for expiring reservations (best-effort)
    """
    token = _get_token(client_id, client_secret, tenant_id)
    vms   = _list_vms_resource_graph(token, subscription_id)

    # Collect all unique regions from actual VMs — use most common for pricing
    regions = Counter(v["location"] for v in vms if v.get("location"))
    primary_region = regions.most_common(1)[0][0] if regions else "eastus"

    # Fetch real per-meter pricing from Retail Prices API
    unique_sizes = list({v["size"] for v in vms if v.get("size")})
    meter_prices = _fetch_retail_prices(unique_sizes, primary_region)

    ri_utilization   = _get_reservation_utilization(token, subscription_id)
    ri_coverage      = _get_reservation_coverage(token, subscription_id, ri_utilization)
    ri_breakeven     = _compute_ri_breakeven(vms, meter_prices)
    sp_gap           = _get_savings_plan_gap(token, subscription_id)
    gen_upgrades     = _detect_generation_upgrades(vms, meter_prices)
    offer_breakdowns = _build_offer_breakdowns(ri_breakeven, meter_prices)
    expiring_ris     = _get_expiring_reservations(token, subscription_id)

    return RISPAnalysis(
        ri_coverage=ri_coverage,
        ri_underutilized=ri_utilization,
        ri_breakeven=ri_breakeven,
        savings_plan_gap=sp_gap,
        generation_upgrades=gen_upgrades,
        offer_breakdowns=offer_breakdowns,
        expiring_ris=expiring_ris,
    )


def detect_hybrid_benefit_opportunities(
    client_id: str,
    client_secret: str,
    tenant_id: str,
    subscription_id: str,
) -> list[CostRecommendation]:
    """
    Identify resources eligible for Azure Hybrid Benefit using Resource Graph.

    Mirrors the FinOps Toolkit approach:
    - VMs: licenseType is empty or does not start with 'Windows', excludes
      Desktop (microsoftwindowsdesktop) and Visual Studio publisher images
    - VM Scale Sets: same logic on virtualMachineProfile.licenseType
    - SQL Server VMs: sqlServerLicenseType != 'AHUB', excludes Developer/Express
    """
    token    = _get_token(client_id, client_secret, tenant_id)
    eligible = _query_ahb_candidates(token, subscription_id)

    if not eligible:
        return []

    vms     = [r for r in eligible if r["resource_type"] != "SQLVirtualMachine"]
    sql_vms = [r for r in eligible if r["resource_type"] == "SQLVirtualMachine"]

    recs: list[CostRecommendation] = []

    # ── Windows VMs / VMSSs ───────────────────────────────────────────────
    if vms:
        total_savings = 0.0
        vm_lines: list[str] = []
        for vm in vms:
            vcpus   = _vcpu_count(vm["size"])
            savings = round(vcpus * _WIN_LICENSE_PER_VCPU_HR * _HOURS_PER_MONTH, 2)
            total_savings += savings
            vm_lines.append(f"{vm['name']} ({vm['size']}, save ${savings:.0f}/mo)")
        recs.append(CostRecommendation(
            type="hybrid_benefit",
            title=(
                f"{len(vms)} Windows VM{' / VMSS' if any(v['resource_type'] == 'VMSS' for v in vms) else ''}"
                f"{'s' if len(vms) > 1 else ''} eligible for Azure Hybrid Benefit"
                f" — save ${total_savings:.0f}/mo"
            ),
            service="Virtual Machines",
            current_monthly_cost_usd=0.0,
            estimated_savings_usd=round(total_savings, 2),
            confidence="high",
            action=(
                "These VMs are paying the Windows Server license component (~$0.044/vCPU/hr). "
                "If you hold Windows Server licenses with active Software Assurance, enable Azure "
                "Hybrid Benefit: VM → Configuration → Azure Hybrid Benefit → On. "
                f"Estimated saving: ${total_savings:.0f}/month."
            ),
            details={
                "eligible_count": len(vms),
                "monthly_savings_usd": round(total_savings, 2),
                "vms": vm_lines[:10],
            },
        ))

    # ── SQL Server VMs ────────────────────────────────────────────────────
    if sql_vms:
        # SQL Server license savings: Standard ≈ $0.10/vCore/hr, Enterprise ≈ $0.32/vCore/hr
        # Use $0.10 as conservative estimate (Standard edition is most common)
        SQL_PER_CORE_HR = 0.10
        total_sql_savings = 0.0
        sql_lines: list[str] = []
        for vm in sql_vms:
            vcpus = _vcpu_count(vm["size"]) if vm.get("size") else 4
            savings = round(vcpus * SQL_PER_CORE_HR * _HOURS_PER_MONTH, 2)
            total_sql_savings += savings
            sql_lines.append(f"{vm['name']} (save ${savings:.0f}/mo)")
        recs.append(CostRecommendation(
            type="hybrid_benefit",
            title=(
                f"{len(sql_vms)} SQL Server VM{('s' if len(sql_vms) > 1 else '')}"
                f" eligible for SQL Server Azure Hybrid Benefit — save ${total_sql_savings:.0f}/mo"
            ),
            service="SQL Virtual Machines",
            current_monthly_cost_usd=0.0,
            estimated_savings_usd=round(total_sql_savings, 2),
            confidence="high",
            action=(
                "These SQL Server VMs are not using AHUB (Azure Hybrid Use Benefit). "
                "If you have SQL Server licenses with active Software Assurance, enable AHUB: "
                "SQL VM resource → Configure → SQL Server License → Azure Hybrid Benefit. "
                f"Estimated saving: ${total_sql_savings:.0f}/month."
            ),
            details={
                "eligible_count": len(sql_vms),
                "monthly_savings_usd": round(total_sql_savings, 2),
                "vms": sql_lines[:10],
            },
        ))

    return recs


# ── shared auth ───────────────────────────────────────────────────────────────

def _get_token(client_id: str, client_secret: str, tenant_id: str) -> str:
    cred = ClientSecretCredential(tenant_id, client_id, client_secret)
    return cred.get_token(f"{_ARM}/.default").token


# ── Azure Resource Graph queries (mirrors FinOps Toolkit approach) ────────────

def _list_vms_resource_graph(token: str, subscription_id: str) -> list[dict]:
    """
    Use Azure Resource Graph to list VMs + VMSSs.
    More efficient than paginated Compute API and works at scale.
    """
    query = """
Resources
| where type =~ 'microsoft.compute/virtualmachines'
    or type =~ 'microsoft.compute/virtualmachinescalesets'
| extend vmSize = iff(
    type =~ 'microsoft.compute/virtualmachines',
    tostring(properties.hardwareProfile.vmSize),
    tostring(properties.sku.name)
  )
| project name, location, vmSize, type,
    licenseType = iff(
      type =~ 'microsoft.compute/virtualmachines',
      tostring(properties.licenseType),
      tostring(properties.virtualMachineProfile.licenseType)
    ),
    osType = iff(
      type =~ 'microsoft.compute/virtualmachines',
      tostring(properties.storageProfile.osDisk.osType),
      tostring(properties.virtualMachineProfile.storageProfile.osDisk.osType)
    )
"""
    return _run_arg_query(token, subscription_id, query, row_to_vm)


def _query_ahb_candidates(token: str, subscription_id: str) -> list[dict]:
    """
    Resource Graph queries mirroring the FinOps Toolkit AHB recommendation logic.

    Windows VMs/VMSSs: Toolkit recommendation f326c065 — osType=Windows,
    publisher not microsoftwindowsdesktop/microsoftvisualstudio,
    licenseType is empty or does not start with 'Windows'.

    SQL VMs: Toolkit recommendation 01decd62 — sqlServerLicenseType != 'AHUB',
    not Developer/Express editions.
    """
    vm_query = """
Resources
| where type =~ 'microsoft.compute/virtualmachines'
| where properties.storageProfile.osDisk.osType =~ 'Windows'
| where not(properties.storageProfile.imageReference.publisher =~ 'microsoftwindowsdesktop')
| where not(properties.storageProfile.imageReference.publisher =~ 'microsoftvisualstudio')
| where isempty(properties.licenseType)
    or not(properties.licenseType startswith 'Windows')
| project name, location,
    vmSize = tostring(properties.hardwareProfile.vmSize),
    licenseType = tostring(properties.licenseType),
    resourceType = 'VirtualMachine'
"""
    vmss_query = """
Resources
| where type =~ 'microsoft.compute/virtualmachinescalesets'
| where properties.virtualMachineProfile.storageProfile.osDisk.osType =~ 'Windows'
| where not(properties.virtualMachineProfile.storageProfile.imageReference.publisher =~ 'microsoftwindowsdesktop')
| where not(properties.virtualMachineProfile.storageProfile.imageReference.publisher =~ 'microsoftvisualstudio')
| where isempty(properties.virtualMachineProfile.licenseType)
    or not(properties.virtualMachineProfile.licenseType startswith 'Windows')
| project name, location,
    vmSize = tostring(properties.sku.name),
    licenseType = tostring(properties.virtualMachineProfile.licenseType),
    resourceType = 'VMSS'
"""
    sql_query = """
Resources
| where type =~ 'microsoft.sqlvirtualmachine/sqlvirtualmachines'
| where properties.sqlServerLicenseType != 'AHUB'
| where not(properties.sqlImageSku in~ ('Developer', 'Express'))
| project name, location,
    vmSize = '',
    licenseType = tostring(properties.sqlServerLicenseType),
    resourceType = 'SQLVirtualMachine'
"""

    def row_to_candidate(row: list, cols: list[str]) -> dict | None:
        idx = {c: i for i, c in enumerate(cols)}
        return {
            "name":          str(row[idx.get("name", 0)] or ""),
            "location":      str(row[idx.get("location", 1)] or "eastus"),
            "size":          str(row[idx.get("vmSize", 2)] or ""),
            "license_type":  str(row[idx.get("licenseType", 3)] or ""),
            "resource_type": str(row[idx.get("resourceType", 4)] or "VirtualMachine"),
        }

    results: list[dict] = []
    for q in (vm_query, vmss_query, sql_query):
        results.extend(_run_arg_query(token, subscription_id, q, row_to_candidate))
    return results


def _run_arg_query(
    token: str,
    subscription_id: str,
    query: str,
    row_mapper,
) -> list[dict]:
    """Execute an Azure Resource Graph query and map rows via row_mapper."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body    = {"subscriptions": [subscription_id], "query": query.strip()}
    results: list[dict] = []
    skip_token: str | None = None
    try:
        while True:
            if skip_token:
                body["options"] = {"$skipToken": skip_token}
            r = requests.post(_ARG, headers=headers, json=body, timeout=30)
            if r.status_code in (400, 403, 404):
                logger.warning("[risp:azure] ARG query rejected (%d): %.200s", r.status_code, r.text)
                break
            r.raise_for_status()
            data     = r.json()
            raw_data = data.get("data") or {}
            # ARG returns data: [] (empty list) for zero-result queries in some API versions
            if isinstance(raw_data, list):
                cols, rows = [], []
            else:
                cols = [c["name"] for c in raw_data.get("columns", [])]
                rows = raw_data.get("rows", [])
            for row in rows:
                item = row_mapper(row, cols)
                if item:
                    results.append(item)
            skip_token = data.get("$skipToken")
            if not skip_token:
                break
    except Exception as exc:
        logger.warning("[risp:azure] ARG query failed: %s", exc)
    return results


def row_to_vm(row: list, cols: list[str]) -> dict | None:
    idx = {c: i for i, c in enumerate(cols)}
    return {
        "name":         str(row[idx.get("name", 0)] or ""),
        "location":     str(row[idx.get("location", 1)] or "eastus"),
        "size":         str(row[idx.get("vmSize", 2)] or ""),
        "type":         str(row[idx.get("type", 3)] or ""),
        "license_type": str(row[idx.get("licenseType", 4)] or ""),
        "os_type":      str(row[idx.get("osType", 5)] or ""),
    }


# ── Azure Retail Prices API — actual per-meter RI pricing ────────────────────

def _fetch_retail_prices(vm_sizes: list[str], region: str = "eastus") -> dict[str, dict]:
    """
    Fetch on-demand and 1-year / 3-year reservation prices from the Azure Retail
    Prices API for the specified VM sizes and region.

    This is the same data source the FinOps Toolkit uses to pre-compute
    commitment discount eligibility per meter — instead of hardcoded discount
    rates, we derive actual savings percentages from the live price sheet.

    Returns:
        {
          "Standard_D4s_v3": {
            "ondemand": 140.16,
            "ri_1yr":    95.31,    # actual 1-yr reserved price
            "ri_3yr":    74.28,    # actual 3-yr reserved price
            "savings_1yr": 32.0,   # %
            "savings_3yr": 47.0,
            "eligible": True       # has a reservation SKU in price sheet
          }, ...
        }
    """
    if not vm_sizes:
        return {}

    # Map Standard_D4s_v3 → "D4s v3" for the Retail Prices API skuName field
    def to_sku_name(sz: str) -> str:
        return " ".join(sz.replace("Standard_", "").replace("_", " ").split())

    sku_to_std: dict[str, str] = {to_sku_name(s): s for s in vm_sizes}
    prices: dict[str, dict] = {s: {"ondemand": 0.0, "ri_1yr": 0.0, "ri_3yr": 0.0,
                                   "savings_1yr": _RI_1YR_FALLBACK * 100,
                                   "savings_3yr": _RI_3YR_FALLBACK * 100,
                                   "eligible": False}
                               for s in vm_sizes}

    def _query(price_type: str, reservation_term: str = "") -> None:
        filter_parts = [
            f"serviceName eq 'Virtual Machines'",
            f"armRegionName eq '{region.lower()}'",
            f"priceType eq '{price_type}'",
        ]
        if reservation_term:
            filter_parts.append(f"reservationTerm eq '{reservation_term}'")
        # Linux only (no Windows — we subtract Windows premium separately)
        filter_parts.append("contains(skuName, 'Linux')")
        url = _PRICES_API + "&$filter=" + " and ".join(filter_parts)

        try:
            while url:
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                data = r.json()
                for item in data.get("Items", []):
                    raw_sku  = item.get("skuName", "")
                    # skuName format: "D4s v3 Linux" — strip " Linux" suffix
                    sku_name = raw_sku.replace(" Linux", "").strip()
                    std_name = sku_to_std.get(sku_name)
                    if not std_name:
                        continue
                    retail   = float(item.get("retailPrice", 0))
                    if retail <= 0:
                        continue
                    entry = prices[std_name]
                    if price_type == "Consumption":
                        # retailPrice is hourly; convert to monthly
                        entry["ondemand"] = round(retail * _HOURS_PER_MONTH, 4)
                    elif price_type == "Reservation":
                        monthly = round(retail / 12, 4) if reservation_term == "1 Year" else round(retail / 36, 4)
                        if reservation_term == "1 Year":
                            entry["ri_1yr"]      = monthly
                            entry["eligible"]    = True
                        else:
                            entry["ri_3yr"]      = monthly
                url = data.get("NextPageLink")
        except Exception as exc:
            logger.warning("[risp:azure] Retail Prices API (%s/%s): %s", price_type, reservation_term, exc)

    _query("Consumption")
    _query("Reservation", "1 Year")
    _query("Reservation", "3 Years")

    # Compute actual savings percentages for meters that have RI pricing
    for entry in prices.values():
        od = entry["ondemand"]
        if od > 0:
            if entry["ri_1yr"] > 0:
                entry["savings_1yr"] = round((1 - entry["ri_1yr"] / od) * 100, 1)
            if entry["ri_3yr"] > 0:
                entry["savings_3yr"] = round((1 - entry["ri_3yr"] / od) * 100, 1)

    return prices


# ── per-meter RI purchase recommendations ────────────────────────────────────

def _compute_ri_breakeven(
    vms: list[dict],
    meter_prices: dict[str, dict],
) -> list[RIBreakevenAnalysis]:
    """
    Group VMs by size (each distinct VM SKU = one Azure billing meter) and
    compute reservation savings using actual prices from the Retail Prices API.

    Only meters that have a reservation SKU in the price sheet are marked
    eligible — same eligibility logic as the FinOps Toolkit.
    """
    size_counts = Counter(v["size"] for v in vms if v.get("size"))
    result: list[RIBreakevenAnalysis] = []

    for size, count in size_counts.most_common(20):
        info   = meter_prices.get(size, {})
        od_unit = info.get("ondemand") or _monthly_cost_fallback(size)
        if od_unit < 15:
            continue
        ri_1yr_unit  = info.get("ri_1yr") or od_unit * (1 - _RI_1YR_FALLBACK)
        savings_pct  = info.get("savings_1yr", _RI_1YR_FALLBACK * 100)
        eligible     = info.get("eligible", True)   # assume eligible when we have no data

        if not eligible and info:
            continue   # meter has no reservation SKU — skip

        total_od    = od_unit * count
        total_ri    = ri_1yr_unit * count

        result.append(RIBreakevenAnalysis(
            instance_type=size,
            region="East US",
            on_demand_monthly_usd=round(total_od, 2),
            ri_monthly_usd=round(total_ri, 2),
            savings_pct=round(savings_pct, 1),
            breakeven_months=1.0,   # no-upfront = immediate savings from month 1
            recommended_count=count,
        ))

    result.sort(key=lambda r: r.on_demand_monthly_usd - r.ri_monthly_usd, reverse=True)
    return result[:10]


# ── savings plan gap via Azure Advisor ───────────────────────────────────────

def _get_savings_plan_gap(token: str, subscription_id: str) -> SavingsPlanGap | None:
    """Pull Azure Advisor Cost recommendations looking for Savings Plan suggestions."""
    try:
        url = (
            f"{_ARM}/subscriptions/{subscription_id}"
            f"/providers/Microsoft.Advisor/recommendations"
            f"?api-version=2023-01-01"
            f"&$filter=Category eq 'Cost'"
        )
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        r.raise_for_status()
        for rec in r.json().get("value", []):
            props   = rec.get("properties", {})
            desc    = props.get("shortDescription", {}).get("problem", "").lower()
            if "savings plan" not in desc and "reservation" not in desc:
                continue
            extended   = props.get("extendedProperties", {})
            savings    = float(extended.get("savingsAmount", 0) or 0)
            commitment = float(extended.get("commitmentAmount", 0) or 0)
            if savings > 0:
                return SavingsPlanGap(
                    current_commitment_usd=0.0,
                    recommended_commitment_usd=round(commitment / (_HOURS_PER_MONTH * 30), 5),
                    potential_savings_usd=round(savings, 2),
                    sp_type="Azure_Savings_Plan",
                )
    except Exception as exc:
        logger.warning("[risp:azure] savings plan gap (Advisor): %s", exc)
    return None


# ── offer breakdown (1-yr vs 3-yr for top meters) ────────────────────────────

def _build_offer_breakdowns(
    ri_breakeven: list[RIBreakevenAnalysis],
    meter_prices: dict[str, dict],
) -> list[OfferBreakdown]:
    result: list[OfferBreakdown] = []
    for rec in ri_breakeven[:5]:
        info    = meter_prices.get(rec.instance_type, {})
        od_unit = rec.on_demand_monthly_usd / max(rec.recommended_count, 1)
        ri_1yr  = info.get("ri_1yr") or od_unit * (1 - _RI_1YR_FALLBACK)
        ri_3yr  = info.get("ri_3yr") or od_unit * (1 - _RI_3YR_FALLBACK)
        sav_1yr = info.get("savings_1yr", _RI_1YR_FALLBACK * 100)
        sav_3yr = info.get("savings_3yr", _RI_3YR_FALLBACK * 100)

        options = [
            PaymentOptionDetail(
                payment_option="NO_UPFRONT",
                term_years=1,
                monthly_cost_usd=round(ri_1yr, 2),
                upfront_cost_usd=0.0,
                effective_hourly_usd=round(ri_1yr / _HOURS_PER_MONTH, 5),
                savings_pct=round(sav_1yr, 1),
                breakeven_months=1.0,
            ),
            PaymentOptionDetail(
                payment_option="NO_UPFRONT",
                term_years=3,
                monthly_cost_usd=round(ri_3yr, 2),
                upfront_cost_usd=0.0,
                effective_hourly_usd=round(ri_3yr / _HOURS_PER_MONTH, 5),
                savings_pct=round(sav_3yr, 1),
                breakeven_months=1.0,
            ),
        ]
        result.append(OfferBreakdown(
            instance_type=rec.instance_type,
            region=rec.region,
            on_demand_monthly_usd=od_unit,
            recommended_count=rec.recommended_count,
            options=options,
        ))
    return result


# ── generation upgrades (v3 → v5) ────────────────────────────────────────────

def _detect_generation_upgrades(
    vms: list[dict],
    meter_prices: dict[str, dict],
) -> list[GenerationUpgrade]:
    size_counts = Counter(v["size"] for v in vms if v.get("size"))
    result: list[GenerationUpgrade] = []

    for size, count in size_counts.items():
        if "_v3" not in size:
            continue
        new_size  = size.replace("_v3", "_v5")
        old_unit  = meter_prices.get(size, {}).get("ondemand") or _monthly_cost_fallback(size)
        new_unit  = meter_prices.get(new_size, {}).get("ondemand") or _monthly_cost_fallback(new_size)
        if not new_unit or new_unit >= old_unit:
            continue
        result.append(GenerationUpgrade(
            current_type=size,
            recommended_type=new_size,
            instance_count=count,
            current_monthly_usd=round(old_unit * count, 2),
            recommended_monthly_usd=round(new_unit * count, 2),
            estimated_savings_usd=round((old_unit - new_unit) * count, 2),
            reason="v5 series (AMD EPYC 7763) delivers ~15% better compute per dollar than v3",
        ))

    result.sort(key=lambda g: g.estimated_savings_usd, reverse=True)
    return result


# ── reservation utilization ───────────────────────────────────────────────────

def _get_reservation_utilization(token: str, subscription_id: str) -> list[RIUtilization]:
    """
    Query Azure Consumption reservationSummaries.
    Requires billing-scope access; returns [] if not available.
    """
    end   = date.today()
    start = end - timedelta(days=30)
    url   = (
        f"{_ARM}/subscriptions/{subscription_id}"
        f"/providers/Microsoft.Consumption/reservationSummaries"
        f"?grain=monthly"
        f"&$filter=properties/UsageDate ge {start} and properties/UsageDate le {end}"
        f"&api-version=2023-05-01"
    )
    result: list[RIUtilization] = []
    try:
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code in (400, 403, 404):
            return result
        r.raise_for_status()
        for item in r.json().get("value", []):
            props      = item.get("properties", {})
            util_pct   = float(props.get("avgUtilizationPercentage", 100))
            if util_pct >= 80:
                continue
            used_h     = float(props.get("usedHours", 0))
            reserved_h = float(props.get("reservedHours", 1)) or 1
            unused_h   = max(reserved_h - used_h, 0)
            amortized  = float(props.get("totalCostWithBenefit", 0) or 0)
            waste      = round(amortized * (1 - util_pct / 100), 2)
            result.append(RIUtilization(
                ri_id=props.get("reservationId", "unknown"),
                instance_type=props.get("skuName", "unknown"),
                region=props.get("reservationOrderId", "unknown"),
                utilization_pct=round(util_pct, 1),
                unused_hours=round(unused_h, 1),
                estimated_waste_usd=waste,
            ))
    except Exception as exc:
        logger.warning("[risp:azure] reservation utilization: %s", exc)
    return result


def _get_reservation_coverage(
    token: str,
    subscription_id: str,
    utilization: list[RIUtilization],
) -> RICoverage | None:
    if not utilization:
        return None
    covered   = sum(u.utilization_pct * 7.3 for u in utilization)
    on_demand = sum(u.unused_hours for u in utilization)
    total     = covered + on_demand or 1
    return RICoverage(
        covered_hours=round(covered, 1),
        on_demand_hours=round(on_demand, 1),
        coverage_pct=round(covered / total * 100, 1),
        on_demand_cost_usd=round(sum(u.estimated_waste_usd for u in utilization), 2),
    )


# ── expiring reservations ─────────────────────────────────────────────────────

def _get_expiring_reservations(token: str, subscription_id: str) -> list[RIExpiry]:
    """List Azure Reservations expiring within 90 days. Requires Capacity read access."""
    cutoff = date.today() + timedelta(days=90)
    today  = date.today()
    result: list[RIExpiry] = []
    try:
        url = (
            f"{_ARM}/subscriptions/{subscription_id}"
            f"/providers/Microsoft.Capacity/reservationOrders?api-version=2022-11-01"
        )
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code in (403, 404):
            return result
        r.raise_for_status()
        for order in r.json().get("value", []):
            for ri_ref in order.get("properties", {}).get("reservations", []):
                ri_id = ri_ref.get("id", "")
                if not ri_id:
                    continue
                dr = requests.get(
                    f"{_ARM}{ri_id}?api-version=2022-11-01",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=15,
                )
                if not dr.ok:
                    continue
                rp          = dr.json().get("properties", {})
                expiry_str  = rp.get("expiryDateTime", "")
                if not expiry_str:
                    continue
                try:
                    expiry = date.fromisoformat(expiry_str[:10])
                except ValueError:
                    continue
                if expiry > cutoff:
                    continue
                sku = rp.get("sku", {}).get("name", "unknown")
                qty = int(rp.get("quantity", 1))
                result.append(RIExpiry(
                    ri_id=ri_id.split("/")[-1],
                    instance_type=sku,
                    region=rp.get("location", "unknown"),
                    instance_count=qty,
                    end_date=str(expiry),
                    days_remaining=(expiry - today).days,
                    monthly_cost_usd=round(_monthly_cost_fallback(sku) * qty, 2),
                ))
    except Exception as exc:
        logger.warning("[risp:azure] expiring reservations: %s", exc)
    result.sort(key=lambda r: r.days_remaining)
    return result


# ── helpers ───────────────────────────────────────────────────────────────────

def _vcpu_count(vm_size: str) -> int:
    """Extract vCPU count from Azure VM size, e.g. Standard_D4s_v3 → 4."""
    m = re.search(r"[A-Za-z](\d+)", vm_size)
    return int(m.group(1)) if m else 2


# Fallback pricing table for when Retail Prices API is unavailable
_VM_LINUX_MONTHLY_FALLBACK: dict[str, float] = {
    "Standard_B1s": 7.59,    "Standard_B1ms": 15.18,   "Standard_B2s":  30.37,
    "Standard_B2ms": 60.74,  "Standard_B4ms": 121.47,  "Standard_B8ms": 242.94,
    "Standard_D2s_v3":  70.08,  "Standard_D4s_v3":  140.16, "Standard_D8s_v3":  280.32,
    "Standard_D16s_v3": 560.64, "Standard_D32s_v3": 1121.28,
    "Standard_D2s_v5":  72.27,  "Standard_D4s_v5":  144.54, "Standard_D8s_v5":  289.09,
    "Standard_D16s_v5": 578.18, "Standard_D32s_v5": 1156.35,
    "Standard_E2s_v3":  91.98,  "Standard_E4s_v3":  183.96, "Standard_E8s_v3":  367.92,
    "Standard_E16s_v3": 735.84, "Standard_E32s_v3": 1471.68,
    "Standard_E2s_v5":  94.17,  "Standard_E4s_v5":  188.35, "Standard_E8s_v5":  376.70,
    "Standard_E16s_v5": 752.89,
    "Standard_F2s_v2":  61.32,  "Standard_F4s_v2":  122.64, "Standard_F8s_v2":  245.28,
    "Standard_F16s_v2": 490.56, "Standard_F32s_v2": 981.12,
    "Standard_A2_v2":   39.42,  "Standard_A4_v2":   82.49,  "Standard_A8_v2":   174.31,
}


def _monthly_cost_fallback(vm_size: str) -> float:
    """Return monthly Linux on-demand cost from fallback table or vCPU estimate."""
    price = _VM_LINUX_MONTHLY_FALLBACK.get(vm_size)
    if price:
        return price
    return round(_vcpu_count(vm_size) * 35.0, 2)
