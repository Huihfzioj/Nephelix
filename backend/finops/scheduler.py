from __future__ import annotations

"""
Schedule execution logic.
apply_schedule() checks whether a PowerSchedule should fire right now and
calls the appropriate cloud SDK to start or stop matching instances.
Called from ScheduleService.execute_due() — triggered externally (cron job /
background task hitting POST /api/v1/schedules/{id}/execute).
"""

import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# How many minutes past the scheduled time we still consider "on time"
_WINDOW_MINUTES = 10


def apply_schedule(sched, now: datetime, creds: dict, cloud_type: str) -> str | None:
    """
    Returns a human-readable action string if something was started/stopped,
    or None if the schedule does not apply at this time.
    """
    day = now.weekday()   # 0=Mon … 6=Sun
    days = sched.days_of_week or []
    if day not in days:
        return None

    hhmm = now.strftime("%H:%M")

    if sched.start_time and _within_window(hhmm, sched.start_time):
        return _run_action("start", sched, creds, cloud_type)

    if sched.stop_time and _within_window(hhmm, sched.stop_time):
        return _run_action("stop", sched, creds, cloud_type)

    return None


def _within_window(current: str, target: str) -> bool:
    """True if current HH:MM is within _WINDOW_MINUTES of target."""
    try:
        ch, cm = map(int, current.split(":"))
        th, tm = map(int, target.split(":"))
        diff = abs((ch * 60 + cm) - (th * 60 + tm))
        return diff <= _WINDOW_MINUTES
    except Exception:
        return False


def _run_action(action: str, sched, creds: dict, cloud_type: str) -> str | None:
    tag_key = sched.resource_tag_key
    tag_val = sched.resource_tag_val

    try:
        if cloud_type == "aws":
            return _aws_action(action, creds, tag_key, tag_val)
        if cloud_type == "azure":
            return _azure_action(action, creds, tag_key, tag_val)
        if cloud_type == "gcp":
            return _gcp_action(action, creds, tag_key, tag_val)
    except Exception as exc:
        logger.error("[scheduler] %s action failed for schedule %s: %s", action, sched.id, exc)
        return f"ERROR: {action} failed — {exc}"

    return None


# ── AWS ───────────────────────────────────────────────────────────────────────

def _aws_action(action: str, creds: dict, tag_key: str | None, tag_val: str | None) -> str:
    import boto3

    filters = [{"Name": "instance-state-name",
                "Values": ["stopped"] if action == "start" else ["running"]}]
    if tag_key and tag_val:
        filters.append({"Name": f"tag:{tag_key}", "Values": [tag_val]})

    ec2 = boto3.client(
        "ec2",
        aws_access_key_id=creds["access_key_id"],
        aws_secret_access_key=creds["secret_access_key"],
        region_name="us-east-1",
    )
    pager = ec2.get_paginator("describe_instances")
    ids = [
        inst["InstanceId"]
        for page in pager.paginate(Filters=filters)
        for res  in page["Reservations"]
        for inst in res["Instances"]
    ]
    if not ids:
        return f"schedule {action}: no matching AWS instances"

    if action == "start":
        ec2.start_instances(InstanceIds=ids)
    else:
        ec2.stop_instances(InstanceIds=ids)

    logger.info("[scheduler] AWS %s: %s", action, ids)
    return f"AWS {action}: {len(ids)} instance(s)"


# ── Azure ─────────────────────────────────────────────────────────────────────

def _azure_action(action: str, creds: dict, tag_key: str | None, tag_val: str | None) -> str:
    import requests
    from azure.identity import ClientSecretCredential

    credential   = ClientSecretCredential(creds["tenant_id"], creds["client_id"], creds["client_secret"])
    token        = credential.get_token("https://management.azure.com/.default").token
    headers      = {"Authorization": f"Bearer {token}"}
    sub          = creds["subscription_id"]
    base         = f"https://management.azure.com/subscriptions/{sub}"
    api_ver      = "2023-03-01"

    # list VMs (optionally filter by tag)
    params: dict = {"api-version": api_ver}
    if tag_key and tag_val:
        params["$filter"] = f"tagName eq '{tag_key}' and tagValue eq '{tag_val}'"

    r = requests.get(f"{base}/providers/Microsoft.Compute/virtualMachines",
                     headers=headers, params=params, timeout=30)
    r.raise_for_status()
    vms = r.json().get("value", [])

    count = 0
    verb  = "start" if action == "start" else "deallocate"
    for vm in vms:
        vm_id = vm["id"]
        op_url = f"https://management.azure.com{vm_id}/{verb}?api-version={api_ver}"
        resp = requests.post(op_url, headers=headers, timeout=30)
        if resp.status_code in (200, 202):
            count += 1

    logger.info("[scheduler] Azure %s: %d VM(s)", action, count)
    return f"Azure {action}: {count} VM(s)"


# ── GCP ───────────────────────────────────────────────────────────────────────

def _gcp_action(action: str, creds: dict, tag_key: str | None, tag_val: str | None) -> str:
    from google.oauth2 import service_account as sa_mod
    from googleapiclient import discovery

    sa_info = json.loads(creds["service_account_json"])
    sa_creds = sa_mod.Credentials.from_service_account_info(
        sa_info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    project = creds["project_id"]
    compute = discovery.build("compute", "v1", credentials=sa_creds, cache_discovery=False)

    agg = compute.instances().aggregatedList(project=project).execute()
    count = 0
    for zone_key, zone_data in agg.get("items", {}).items():
        zone = zone_key.split("/")[-1]
        for inst in zone_data.get("instances", []):
            labels = inst.get("labels", {})
            if tag_key and tag_val and labels.get(tag_key) != tag_val:
                continue
            status = inst.get("status", "")
            name   = inst["name"]
            if action == "start" and status == "TERMINATED":
                compute.instances().start(project=project, zone=zone, instance=name).execute()
                count += 1
            elif action == "stop" and status == "RUNNING":
                compute.instances().stop(project=project, zone=zone, instance=name).execute()
                count += 1

    logger.info("[scheduler] GCP %s: %d instance(s)", action, count)
    return f"GCP {action}: {count} instance(s)"
