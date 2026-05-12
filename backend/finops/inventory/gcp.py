from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from googleapiclient import discovery

from backend.shared.schemas.finops import DiscoveredResource, OrphanedResource, TagCoverage

logger = logging.getLogger(__name__)

_DISK_STD_PER_GB  = 0.04
_STATIC_IP_HOURLY = 0.01
_SNAP_PER_GB      = 0.026
_LB_MONTHLY_COST  = 18.0
_MONITORING_BASE  = "https://monitoring.googleapis.com/v3"
_LOGGING_BASE     = "https://logging.googleapis.com/v2"

# OptScale thresholds
_CPU_THRESHOLD_PCT = 5.0
_NET_THRESHOLD_BPS = 1000.0
_DAYS_THRESHOLD    = 7
_SHORT_LIVED_HOURS = 6
_WINDOW_SECS       = _DAYS_THRESHOLD * 86400


def _build_creds(service_account_json: str):
    return service_account.Credentials.from_service_account_info(
        json.loads(service_account_json),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


def _build_compute(service_account_json: str):
    return discovery.build(
        "compute", "v1", credentials=_build_creds(service_account_json), cache_discovery=False
    )


def _monitoring_list(
    session: AuthorizedSession,
    project_id: str,
    metric_filter: str,
    start: datetime,
    end: datetime,
    aligner: str,
    reducer: str = "REDUCE_NONE",
) -> list[dict]:
    """Fetch Cloud Monitoring time series, handle pagination."""
    url = f"{_MONITORING_BASE}/projects/{project_id}/timeSeries"
    params = {
        "filter": metric_filter,
        "interval.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "aggregation.alignmentPeriod": f"{_WINDOW_SECS}s",
        "aggregation.perSeriesAligner": aligner,
        "aggregation.crossSeriesReducer": reducer,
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


def _logging_entries(
    session: AuthorizedSession,
    project_id: str,
    log_filter: str,
    start: datetime,
    end: datetime,
) -> list[dict]:
    """Fetch Cloud Logging entries, handle pagination."""
    url = f"{_LOGGING_BASE}/entries:list"
    body = {
        "resourceNames": [f"projects/{project_id}"],
        "filter": log_filter,
        "orderBy": "timestamp asc",
        "pageSize": 1000,
    }
    entries = []
    page_token = None
    while True:
        if page_token:
            body["pageToken"] = page_token
        r = session.post(url, json=body, timeout=60)
        r.raise_for_status()
        resp = r.json()
        entries.extend(resp.get("entries", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return entries


def detect_orphans_gcp(service_account_json: str, project_id: str) -> list[OrphanedResource]:
    compute = _build_compute(service_account_json)
    creds   = _build_creds(service_account_json)
    session = AuthorizedSession(creds)
    orphans: list[OrphanedResource] = []

    orphans.extend(_detect_disks(compute, project_id))
    orphans.extend(_detect_static_ips(compute, project_id))
    orphans.extend(_detect_stopped_instances(compute, project_id))
    orphans.extend(_detect_abandoned_instances(compute, session, project_id))
    orphans.extend(_detect_obsolete_snapshots(compute, project_id))
    orphans.extend(_detect_abandoned_load_balancers(compute, session, project_id))
    orphans.extend(_detect_obsolete_images(compute, project_id))
    orphans.extend(_detect_short_lived_instances(session, project_id))

    return orphans


# ── existing checks ───────────────────────────────────────────────────────

def _detect_disks(compute, project_id: str) -> list[OrphanedResource]:
    result = []
    try:
        res = compute.disks().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for disk in zone_data.get("disks", []):
                if not disk.get("users"):
                    size_gb = int(disk.get("sizeGb", 0))
                    zone    = disk.get("zone", "").split("/")[-1]
                    result.append(OrphanedResource(
                        resource_id=disk["selfLink"],
                        resource_type="volume",
                        name=disk["name"],
                        region=zone,
                        estimated_monthly_cost_usd=round(size_gb * _DISK_STD_PER_GB, 2),
                        reason="Persistent disk not attached to any instance",
                        details={
                            "size_gb": size_gb,
                            "disk_type": disk.get("type", "").split("/")[-1],
                        },
                    ))
    except Exception as exc:
        logger.warning("[inventory:gcp] disks: %s", exc)
    return result


def _detect_static_ips(compute, project_id: str) -> list[OrphanedResource]:
    result = []
    try:
        res = compute.addresses().aggregatedList(project=project_id).execute()
        for region_data in res.get("items", {}).values():
            for addr in region_data.get("addresses", []):
                if addr.get("status") == "RESERVED":
                    region = addr.get("region", "").split("/")[-1]
                    result.append(OrphanedResource(
                        resource_id=addr["selfLink"],
                        resource_type="ip",
                        name=addr["name"],
                        region=region,
                        estimated_monthly_cost_usd=round(_STATIC_IP_HOURLY * 24 * 30, 2),
                        reason="Static IP reserved but not attached to any resource",
                        details={"address": addr.get("address", "")},
                    ))
    except Exception as exc:
        logger.warning("[inventory:gcp] static IPs: %s", exc)
    return result


def _detect_stopped_instances(compute, project_id: str) -> list[OrphanedResource]:
    """TERMINATED instances stopped > _DAYS_THRESHOLD days (using lastStopTimestamp)."""
    now    = datetime.now(timezone.utc)
    result = []
    try:
        res = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") != "TERMINATED":
                    continue
                zone = inst.get("zone", "").split("/")[-1]

                # lastStopTimestamp available in newer GCP API responses
                stop_ts = inst.get("lastStopTimestamp", "")
                if stop_ts:
                    try:
                        stopped_since = datetime.fromisoformat(stop_ts.replace("Z", "+00:00"))
                        days = (now - stopped_since).days
                        if days < _DAYS_THRESHOLD:
                            continue
                        stop_detail = f"{days} days ago"
                    except ValueError:
                        stop_detail = "unknown duration"
                else:
                    stop_detail = "unknown duration"

                result.append(OrphanedResource(
                    resource_id=inst["selfLink"],
                    resource_type="stopped_instance",
                    name=inst["name"],
                    region=zone,
                    estimated_monthly_cost_usd=0.0,
                    reason=f"Instance stopped {stop_detail} — persistent disks still billed",
                    details={
                        "machine_type": inst.get("machineType", "").split("/")[-1],
                        "last_stop_timestamp": stop_ts,
                    },
                ))
    except Exception as exc:
        logger.warning("[inventory:gcp] stopped instances: %s", exc)
    return result


# ── new checks (OptScale parity) ──────────────────────────────────────────

def _detect_abandoned_instances(
    compute, session: AuthorizedSession, project_id: str
) -> list[OrphanedResource]:
    """Running instances with avg CPU < 5% and avg network < 1000 bps for 7+ days."""
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_DAYS_THRESHOLD)

    # Build instance_id (numeric) → instance info map for RUNNING instances
    instances: dict[str, dict] = {}
    try:
        res = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") != "RUNNING":
                    continue
                created_str = inst.get("creationTimestamp", "")
                if created_str:
                    try:
                        created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                        if (now - created).days < _DAYS_THRESHOLD:
                            continue
                    except ValueError:
                        pass
                instances[str(inst["id"])] = inst
    except Exception as exc:
        logger.warning("[inventory:gcp] instances for abandoned check: %s", exc)
        return []

    if not instances:
        return []

    # Fetch CPU utilization (0.0–1.0 scale)
    cpu_by_id: dict[str, float] = {}
    try:
        series = _monitoring_list(
            session, project_id,
            'metric.type="compute.googleapis.com/instance/cpu/utilization"',
            start, now,
            aligner="ALIGN_MEAN",
        )
        for ts in series:
            iid    = ts.get("resource", {}).get("labels", {}).get("instance_id", "")
            points = ts.get("points", [])
            if iid and points:
                vals = [p["value"].get("doubleValue", 0.0) for p in points]
                cpu_by_id[iid] = (sum(vals) / len(vals)) * 100
    except Exception as exc:
        logger.warning("[inventory:gcp] monitoring CPU: %s", exc)
        return []

    # Fetch sent bytes count
    net_by_id: dict[str, float] = {}
    try:
        series = _monitoring_list(
            session, project_id,
            'metric.type="compute.googleapis.com/instance/network/sent_bytes_count"',
            start, now,
            aligner="ALIGN_SUM",
        )
        for ts in series:
            iid    = ts.get("resource", {}).get("labels", {}).get("instance_id", "")
            points = ts.get("points", [])
            if iid and points:
                total_bytes = sum(p["value"].get("int64Value", 0) for p in points)
                net_by_id[iid] = total_bytes * 8 / _WINDOW_SECS
    except Exception as exc:
        logger.warning("[inventory:gcp] monitoring network: %s", exc)

    result = []
    for iid, inst in instances.items():
        avg_cpu = cpu_by_id.get(iid, 0.0)
        avg_bps = net_by_id.get(iid, 0.0)
        if avg_cpu >= _CPU_THRESHOLD_PCT:
            continue
        if iid in net_by_id and avg_bps >= _NET_THRESHOLD_BPS:
            continue
        zone = inst.get("zone", "").split("/")[-1]
        result.append(OrphanedResource(
            resource_id=inst["selfLink"],
            resource_type="abandoned_instance",
            name=inst["name"],
            region=zone,
            estimated_monthly_cost_usd=0.0,
            reason=(
                f"Instance idle {_DAYS_THRESHOLD}+ days: "
                f"avg CPU {avg_cpu:.1f}%, network {avg_bps:.0f} bps"
            ),
            details={
                "machine_type": inst.get("machineType", "").split("/")[-1],
                "avg_cpu_pct": round(avg_cpu, 2),
                "avg_net_bps": round(avg_bps, 2),
            },
        ))
    return result


def _detect_obsolete_snapshots(compute, project_id: str) -> list[OrphanedResource]:
    """Snapshots whose source disk no longer exists in the project."""
    # Collect all disk self-links
    disk_links: set[str] = set()
    try:
        res = compute.disks().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for disk in zone_data.get("disks", []):
                disk_links.add(disk["selfLink"])
    except Exception as exc:
        logger.warning("[inventory:gcp] disks for snapshot ref: %s", exc)
        return []

    result = []
    try:
        req = compute.snapshots().list(project=project_id)
        while req:
            res = req.execute()
            for snap in res.get("items", []):
                source_disk = snap.get("sourceDisk", "")
                if not source_disk:
                    continue  # Created from image or other source — skip
                if source_disk in disk_links:
                    continue
                size_gb = int(snap.get("diskSizeGb", 0))
                result.append(OrphanedResource(
                    resource_id=snap["selfLink"],
                    resource_type="obsolete_snapshot",
                    name=snap["name"],
                    region=snap.get("storageLocations", ["unknown"])[0],
                    estimated_monthly_cost_usd=round(size_gb * _SNAP_PER_GB, 2),
                    reason="Snapshot source disk no longer exists",
                    details={
                        "size_gb": size_gb,
                        "source_disk": source_disk,
                        "creation_timestamp": snap.get("creationTimestamp", ""),
                    },
                ))
            req = compute.snapshots().list_next(req, res)
    except Exception as exc:
        logger.warning("[inventory:gcp] snapshots: %s", exc)
    return result


def _detect_abandoned_load_balancers(
    compute, session: AuthorizedSession, project_id: str
) -> list[OrphanedResource]:
    """Forwarding rules (GCP LBs) with zero request traffic over 7 days."""
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=_DAYS_THRESHOLD)

    # Collect forwarding rules (external LBs)
    fwd_rules: dict[str, dict] = {}
    try:
        res = compute.forwardingRules().aggregatedList(project=project_id).execute()
        for region_data in res.get("items", {}).values():
            for rule in region_data.get("forwardingRules", []):
                fwd_rules[rule["name"]] = rule
    except Exception as exc:
        logger.warning("[inventory:gcp] forwarding rules: %s", exc)
        return []

    if not fwd_rules:
        return []

    # Check HTTPS LB request count
    rule_traffic: dict[str, int] = {}
    try:
        series = _monitoring_list(
            session, project_id,
            'metric.type="loadbalancing.googleapis.com/https/request_count"',
            start, now,
            aligner="ALIGN_SUM",
        )
        for ts in series:
            rule_name = ts.get("resource", {}).get("labels", {}).get("forwarding_rule_name", "")
            points    = ts.get("points", [])
            if rule_name:
                total = sum(p["value"].get("int64Value", 0) for p in points)
                rule_traffic[rule_name] = rule_traffic.get(rule_name, 0) + total
    except Exception as exc:
        logger.warning("[inventory:gcp] LB monitoring: %s", exc)

    result = []
    for name, rule in fwd_rules.items():
        # Only flag if we have monitoring data and it shows zero traffic
        if name not in rule_traffic:
            continue
        if rule_traffic[name] > 0:
            continue
        region = rule.get("region", "").split("/")[-1] or "global"
        result.append(OrphanedResource(
            resource_id=rule["selfLink"],
            resource_type="abandoned_load_balancer",
            name=name,
            region=region,
            estimated_monthly_cost_usd=_LB_MONTHLY_COST,
            reason=f"Load balancer had zero HTTPS requests over {_DAYS_THRESHOLD} days",
            details={
                "ip_address": rule.get("IPAddress", ""),
                "load_balancing_scheme": rule.get("loadBalancingScheme", ""),
            },
        ))
    return result


def _detect_obsolete_images(compute, project_id: str) -> list[OrphanedResource]:
    """Custom images not referenced by any non-terminated instance in the project."""
    # Collect all image IDs used by instances
    used_image_ids: set[str] = set()
    try:
        res = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for inst in zone_data.get("instances", []):
                if inst.get("status") == "TERMINATED":
                    continue
                for disk in inst.get("disks", []):
                    src = disk.get("source", "")
                    # source is a disk selfLink; we need the image the disk was created from
                    # We'll get this by cross-referencing with disk.sourceImage below
    except Exception as exc:
        logger.warning("[inventory:gcp] instances for image ref: %s", exc)

    # Collect disk -> sourceImage mapping
    try:
        res = compute.disks().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
            for disk in zone_data.get("disks", []):
                if img := disk.get("sourceImage", ""):
                    used_image_ids.add(img.split("/")[-1])  # image name
    except Exception as exc:
        logger.warning("[inventory:gcp] disks for image ref: %s", exc)

    result = []
    try:
        req = compute.images().list(project=project_id)
        while req:
            res = req.execute()
            for img in res.get("items", []):
                if img.get("deprecated"):
                    continue
                if img["name"] not in used_image_ids:
                    result.append(OrphanedResource(
                        resource_id=img["selfLink"],
                        resource_type="obsolete_ami",
                        name=img["name"],
                        region="global",
                        estimated_monthly_cost_usd=0.0,
                        reason="Custom image not referenced by any disk in the project",
                        details={
                            "creation_timestamp": img.get("creationTimestamp", ""),
                            "disk_size_gb": img.get("diskSizeGb", 0),
                            "status": img.get("status", ""),
                        },
                    ))
            req = compute.images().list_next(req, res)
    except Exception as exc:
        logger.warning("[inventory:gcp] images: %s", exc)
    return result


def _detect_short_lived_instances(
    session: AuthorizedSession, project_id: str
) -> list[OrphanedResource]:
    """Instances created and deleted within 6 hours (Cloud Audit Log-based)."""
    now   = datetime.now(timezone.utc)
    start = now - timedelta(days=90)

    log_filter = (
        f'logName="projects/{project_id}/logs/cloudaudit.googleapis.com%2Factivity" '
        f'AND protoPayload.methodName=("v1.compute.instances.insert" OR "v1.compute.instances.delete") '
        f'AND timestamp>="{start.strftime("%Y-%m-%dT%H:%M:%SZ")}"'
    )

    create_times: dict[str, datetime] = {}
    delete_times: dict[str, datetime] = {}

    try:
        entries = _logging_entries(session, project_id, log_filter, start, now)
        for entry in entries:
            method = entry.get("protoPayload", {}).get("methodName", "")
            ts_str = entry.get("timestamp", "")
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            except ValueError:
                continue
            # Instance name from resource labels
            labels = entry.get("resource", {}).get("labels", {})
            iname  = labels.get("instance_id", "") or labels.get("instance_name", "")
            if not iname:
                continue
            if "insert" in method:
                if iname not in create_times or ts < create_times[iname]:
                    create_times[iname] = ts
            elif "delete" in method:
                if iname not in delete_times or ts > delete_times[iname]:
                    delete_times[iname] = ts
    except Exception as exc:
        logger.warning("[inventory:gcp] audit log short-lived: %s", exc)
        return []

    result = []
    for iname, del_time in delete_times.items():
        if iname not in create_times:
            continue
        lifetime_h = (del_time - create_times[iname]).total_seconds() / 3600
        if 0 < lifetime_h < _SHORT_LIVED_HOURS:
            result.append(OrphanedResource(
                resource_id=iname,
                resource_type="short_lived_instance",
                name=iname,
                region="unknown",
                estimated_monthly_cost_usd=0.0,
                reason=f"Instance ran only {lifetime_h:.1f}h — possible misconfiguration or runaway automation",
                details={
                    "created_at": str(create_times[iname]),
                    "deleted_at": str(del_time),
                    "lifetime_hours": round(lifetime_h, 2),
                },
            ))
    return result


# ── tag coverage ──────────────────────────────────────────────────────────

def get_tag_coverage_gcp(service_account_json: str, project_id: str) -> TagCoverage:
    compute = _build_compute(service_account_json)
    total   = 0
    tagged  = 0
    untagged_sample: list[str] = []

    try:
        res = compute.instances().aggregatedList(project=project_id).execute()
        for zone_data in res.get("items", {}).values():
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


def list_all_resources_gcp(
    service_account_json: str, project_id: str
) -> list[DiscoveredResource]:
    """Return all discoverable resources in a GCP project (Komiser pattern)."""
    discovered: list[DiscoveredResource] = []
    creds   = _build_creds(service_account_json)
    compute = _build_compute(service_account_json)

    # ── Compute: VM instances ─────────────────────────────────────────────────
    try:
        result = compute.instances().aggregatedList(project=project_id).execute()
        for zone_scope in result.get("items", {}).values():
            for inst in zone_scope.get("instances", []):
                discovered.append(DiscoveredResource(
                    resource_id=inst["selfLink"],
                    resource_type="gce_instance",
                    name=inst["name"],
                    region=inst.get("zone", "").split("/")[-1],
                    tags=inst.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
        logger.info("[gcp] instances → %d", sum(
            len(s.get("instances", [])) for s in result.get("items", {}).values()
        ))
    except Exception as exc:
        logger.warning("[gcp] list instances: %s", exc)

    # ── Compute: Persistent disks ─────────────────────────────────────────────
    try:
        result = compute.disks().aggregatedList(project=project_id).execute()
        for zone_scope in result.get("items", {}).values():
            for disk in zone_scope.get("disks", []):
                discovered.append(DiscoveredResource(
                    resource_id=disk["selfLink"],
                    resource_type="volume",
                    name=disk["name"],
                    region=disk.get("zone", "").split("/")[-1],
                    tags=disk.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
    except Exception as exc:
        logger.warning("[gcp] list disks: %s", exc)

    # ── Compute: Snapshots ────────────────────────────────────────────────────
    try:
        result = compute.snapshots().list(project=project_id).execute()
        for snap in result.get("items", []):
            discovered.append(DiscoveredResource(
                resource_id=snap["selfLink"],
                resource_type="snapshot",
                name=snap["name"],
                region="global",
                tags=snap.get("labels", {}),
                monthly_cost_usd=0.0,
            ))
    except Exception as exc:
        logger.warning("[gcp] list snapshots: %s", exc)

    # ── GCS buckets ───────────────────────────────────────────────────────────
    try:
        storage = discovery.build("storage", "v1", credentials=creds, cache_discovery=False)
        req = storage.buckets().list(project=project_id)
        while req:
            result = req.execute()
            for bucket in result.get("items", []):
                discovered.append(DiscoveredResource(
                    resource_id=f"//storage.googleapis.com/{bucket['name']}",
                    resource_type="gcs_bucket",
                    name=bucket["name"],
                    region=bucket.get("location", ""),
                    tags=bucket.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
            req = storage.buckets().list_next(req, result)
    except Exception as exc:
        logger.warning("[gcp] list buckets: %s", exc)

    # ── GKE clusters ──────────────────────────────────────────────────────────
    try:
        container = discovery.build("container", "v1", credentials=creds, cache_discovery=False)
        result = container.projects().locations().clusters().list(
            parent=f"projects/{project_id}/locations/-"
        ).execute()
        for cluster in result.get("clusters", []):
            discovered.append(DiscoveredResource(
                resource_id=cluster.get("selfLink", cluster["name"]),
                resource_type="gke_cluster",
                name=cluster["name"],
                region=cluster.get("location", ""),
                tags=cluster.get("resourceLabels", {}),
                monthly_cost_usd=0.0,
            ))
    except Exception as exc:
        logger.warning("[gcp] list GKE: %s", exc)

    # ── Cloud SQL instances ───────────────────────────────────────────────────
    try:
        sqladmin = discovery.build("sqladmin", "v1", credentials=creds, cache_discovery=False)
        result   = sqladmin.instances().list(project=project_id).execute()
        for inst in result.get("items", []):
            discovered.append(DiscoveredResource(
                resource_id=f"//cloudsql.googleapis.com/projects/{project_id}/instances/{inst['name']}",
                resource_type="cloud_sql",
                name=inst["name"],
                region=inst.get("region", ""),
                tags=inst.get("userLabels", {}),
                monthly_cost_usd=0.0,
            ))
    except Exception as exc:
        logger.warning("[gcp] list Cloud SQL: %s", exc)

    # ── Cloud Functions (v2) ──────────────────────────────────────────────────
    try:
        functions = discovery.build(
            "cloudfunctions", "v2", credentials=creds, cache_discovery=False
        )
        result = functions.projects().locations().functions().list(
            parent=f"projects/{project_id}/locations/-"
        ).execute()
        for fn in result.get("functions", []):
            name = fn["name"].split("/")[-1]
            region = fn["name"].split("/")[3] if "/locations/" in fn["name"] else ""
            discovered.append(DiscoveredResource(
                resource_id=fn["name"],
                resource_type="cloud_function",
                name=name,
                region=region,
                tags=fn.get("labels", {}),
                monthly_cost_usd=0.0,
            ))
    except Exception as exc:
        logger.warning("[gcp] list Cloud Functions: %s", exc)

    # ── BigQuery datasets ─────────────────────────────────────────────────────
    try:
        bq  = discovery.build("bigquery", "v2", credentials=creds, cache_discovery=False)
        req = bq.datasets().list(projectId=project_id)
        while req:
            result = req.execute()
            for ds in result.get("datasets", []):
                ds_id    = ds["datasetReference"]["datasetId"]
                location = ds.get("location", "")
                discovered.append(DiscoveredResource(
                    resource_id=(
                        f"//bigquery.googleapis.com/projects/{project_id}/datasets/{ds_id}"
                    ),
                    resource_type="bigquery_dataset",
                    name=ds_id,
                    region=location,
                    tags=ds.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
            req = bq.datasets().list_next(req, result)
    except Exception as exc:
        logger.warning("[gcp] list BigQuery datasets: %s", exc)

    # ── Pub/Sub topics ────────────────────────────────────────────────────────
    try:
        pubsub = discovery.build("pubsub", "v1", credentials=creds, cache_discovery=False)
        req = pubsub.projects().topics().list(project=f"projects/{project_id}")
        while req:
            result = req.execute()
            for topic in result.get("topics", []):
                name = topic["name"].split("/")[-1]
                discovered.append(DiscoveredResource(
                    resource_id=topic["name"],
                    resource_type="pubsub_topic",
                    name=name,
                    region="global",
                    tags=topic.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
            req = pubsub.projects().topics().list_next(req, result)
    except Exception as exc:
        logger.warning("[gcp] list Pub/Sub topics: %s", exc)

    # ── Cloud Run services ────────────────────────────────────────────────────
    try:
        run = discovery.build("run", "v2", credentials=creds, cache_discovery=False)
        req = run.projects().locations().services().list(
            parent=f"projects/{project_id}/locations/-"
        )
        while req:
            result = req.execute()
            for svc in result.get("services", []):
                name   = svc["name"].split("/")[-1]
                region = svc["name"].split("/")[3] if "/locations/" in svc["name"] else ""
                discovered.append(DiscoveredResource(
                    resource_id=svc["name"],
                    resource_type="cloud_run",
                    name=name,
                    region=region,
                    tags=svc.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
            req = run.projects().locations().services().list_next(req, result)
    except Exception as exc:
        logger.warning("[gcp] list Cloud Run services: %s", exc)

    # ── Artifact Registry repositories ────────────────────────────────────────
    try:
        ar  = discovery.build(
            "artifactregistry", "v1", credentials=creds, cache_discovery=False
        )
        req = ar.projects().locations().repositories().list(
            parent=f"projects/{project_id}/locations/-"
        )
        while req:
            result = req.execute()
            for repo in result.get("repositories", []):
                name   = repo["name"].split("/")[-1]
                region = repo["name"].split("/")[3] if "/locations/" in repo["name"] else ""
                discovered.append(DiscoveredResource(
                    resource_id=repo["name"],
                    resource_type="artifact_registry",
                    name=name,
                    region=region,
                    tags=repo.get("labels", {}),
                    monthly_cost_usd=0.0,
                ))
            req = ar.projects().locations().repositories().list_next(req, result)
    except Exception as exc:
        logger.warning("[gcp] list Artifact Registry repos: %s", exc)

    logger.info("[gcp] discovered %d resources in project %s", len(discovered), project_id)
    return discovered
