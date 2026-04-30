from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import RightsizingRecommendation

logger = logging.getLogger(__name__)

_MONITORING_BASE = "https://monitoring.googleapis.com/v3"
_WINDOW_DAYS     = 14
_WINDOW_SECS     = _WINDOW_DAYS * 86400
_CPU_HIGH_CONF   = 10.0
_CPU_MED_CONF    = 40.0
_HOURS_PER_MONTH = 730

# GCP machine type family → ordered vcpu counts (smallest → largest)
_GCP_FAMILIES: dict[str, list[int]] = {
    "n1-standard":   [1, 2, 4, 8, 16, 32, 64, 96],
    "n1-highmem":    [2, 4, 8, 16, 32, 64, 96],
    "n1-highcpu":    [2, 4, 8, 16, 32, 64, 96],
    "n2-standard":   [2, 4, 8, 16, 32, 48, 64, 80, 96, 128],
    "n2-highmem":    [2, 4, 8, 16, 32, 48, 64, 96, 128],
    "n2-highcpu":    [2, 4, 8, 16, 32, 48, 64, 96],
    "n2d-standard":  [2, 4, 8, 16, 32, 48, 64, 80, 96, 128, 224],
    "e2-standard":   [2, 4, 8, 16, 32],
    "e2-highmem":    [2, 4, 8, 16],
    "e2-highcpu":    [2, 4, 8, 16, 32],
    "c2-standard":   [4, 8, 16, 30, 60],
    "c3-standard":   [4, 8, 22, 44, 88, 176],
}

# Approximate on-demand prices (us-central1) $/hr including sustained use discount
# Using base rates from GCP pricing (no SUD)
_GCP_PRICES: dict[str, float] = {
    # n1-standard ($/hr, on-demand)
    "n1-standard-1": 0.0475, "n1-standard-2": 0.095, "n1-standard-4": 0.19,
    "n1-standard-8": 0.38, "n1-standard-16": 0.76, "n1-standard-32": 1.52,
    "n1-standard-64": 3.04, "n1-standard-96": 4.56,
    # n2-standard
    "n2-standard-2": 0.0971, "n2-standard-4": 0.1942, "n2-standard-8": 0.3885,
    "n2-standard-16": 0.7769, "n2-standard-32": 1.5539, "n2-standard-48": 2.3308,
    "n2-standard-64": 3.1078, "n2-standard-80": 3.8847, "n2-standard-96": 4.6617,
    # e2-standard (cheapest general purpose)
    "e2-standard-2": 0.067, "e2-standard-4": 0.134, "e2-standard-8": 0.268,
    "e2-standard-16": 0.536, "e2-standard-32": 1.072,
    # e2-highmem
    "e2-highmem-2": 0.09, "e2-highmem-4": 0.18, "e2-highmem-8": 0.36, "e2-highmem-16": 0.72,
    # n2-highmem
    "n2-highmem-2": 0.131, "n2-highmem-4": 0.262, "n2-highmem-8": 0.524,
    "n2-highmem-16": 1.048, "n2-highmem-32": 2.096, "n2-highmem-48": 3.144,
    "n2-highmem-64": 4.192, "n2-highmem-96": 6.288,
    # c2-standard
    "c2-standard-4": 0.209, "c2-standard-8": 0.418, "c2-standard-16": 0.835,
    "c2-standard-30": 1.566, "c2-standard-60": 3.132,
    # c3-standard
    "c3-standard-4": 0.2088, "c3-standard-8": 0.4176, "c3-standard-22": 1.1484,
    "c3-standard-44": 2.2968, "c3-standard-88": 4.5936, "c3-standard-176": 9.1872,
}


def rightsize_gcp(service_account_json: str, project_id: str) -> list[RightsizingRecommendation]:
    creds   = service_account.Credentials.from_service_account_info(
        json.loads(service_account_json),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    compute = discovery.build("compute", "v1", credentials=creds, cache_discovery=False)
    session = AuthorizedSession(creds)

    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_WINDOW_DAYS)

    # Fetch CPU utilization for all instances in one batch query
    cpu_by_id: dict[str, float] = {}
    try:
        series = _monitoring_list(
            session, project_id,
            'metric.type="compute.googleapis.com/instance/cpu/utilization"',
            start, now,
        )
        for ts in series:
            iid    = ts.get("resource", {}).get("labels", {}).get("instance_id", "")
            points = ts.get("points", [])
            if iid and points:
                vals = [p["value"].get("doubleValue", 0.0) for p in points]
                cpu_by_id[iid] = (sum(vals) / len(vals)) * 100
    except Exception as exc:
        logger.warning("[rightsizing:gcp] monitoring CPU: %s", exc)
        return []

    results: list[RightsizingRecommendation] = []
    try:
        res = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") != "RUNNING":
                    continue
                rec = _analyze_instance(inst, cpu_by_id)
                if rec:
                    results.append(rec)
    except Exception as exc:
        logger.warning("[rightsizing:gcp] instance list: %s", exc)

    results.sort(key=lambda r: r.estimated_savings_usd, reverse=True)
    return results


def _analyze_instance(inst: dict, cpu_by_id: dict[str, float]) -> RightsizingRecommendation | None:
    iid       = str(inst.get("id", ""))
    avg_cpu   = cpu_by_id.get(iid)
    if avg_cpu is None:
        return None
    if avg_cpu >= _CPU_MED_CONF:
        return None

    machine_type = inst.get("machineType", "").split("/")[-1]
    zone         = inst.get("zone", "").split("/")[-1]

    # Parse family and vcpu count: "n2-standard-8" → family="n2-standard", vcpus=8
    parts = machine_type.rsplit("-", 1)
    if len(parts) != 2:
        return None
    family, size_str = parts[0], parts[1]
    if family not in _GCP_FAMILIES:
        return None
    try:
        vcpus = int(size_str)
    except ValueError:
        return None

    sizes  = _GCP_FAMILIES[family]
    if vcpus not in sizes:
        return None
    idx = sizes.index(vcpus)
    if idx == 0:
        return None

    step       = 2 if avg_cpu < _CPU_HIGH_CONF else 1
    new_idx    = max(0, idx - step)
    new_vcpus  = sizes[new_idx]
    new_type   = f"{family}-{new_vcpus}"
    confidence = "high" if avg_cpu < _CPU_HIGH_CONF else "medium"

    current_hr = _GCP_PRICES.get(machine_type)
    new_hr     = _GCP_PRICES.get(new_type)
    if current_hr is None or new_hr is None:
        return None

    current_mo = round(current_hr * _HOURS_PER_MONTH, 2)
    new_mo     = round(new_hr * _HOURS_PER_MONTH, 2)
    savings    = round(current_mo - new_mo, 2)
    if savings <= 0:
        return None

    return RightsizingRecommendation(
        resource_id=inst["selfLink"],
        resource_type="gce",
        name=inst["name"],
        region=zone,
        current_type=machine_type,
        recommended_type=new_type,
        current_monthly_cost_usd=current_mo,
        estimated_monthly_cost_usd=new_mo,
        estimated_savings_usd=savings,
        avg_cpu_pct=round(avg_cpu, 1),
        avg_memory_pct=None,
        confidence=confidence,
        reason=(
            f"Instance underutilized over {_WINDOW_DAYS} days: avg CPU {avg_cpu:.1f}%"
        ),
    )


def _monitoring_list(
    session: AuthorizedSession,
    project_id: str,
    metric_filter: str,
    start: datetime,
    end: datetime,
) -> list[dict]:
    url    = f"{_MONITORING_BASE}/projects/{project_id}/timeSeries"
    params = {
        "filter": metric_filter,
        "interval.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "aggregation.alignmentPeriod": f"{_WINDOW_SECS}s",
        "aggregation.perSeriesAligner": "ALIGN_MEAN",
    }
    series = []
    while True:
        r = session.get(url, params=params, timeout=30)
        r.raise_for_status()
        body = r.json()
        series.extend(body.get("timeSeries", []))
        page_token = body.get("nextPageToken")
        if not page_token:
            break
        params = {"pageToken": page_token}
    return series
