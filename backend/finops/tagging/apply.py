"""Bulk tag operations — apply / remove tags on cloud resources in-place."""
from __future__ import annotations

import logging
from typing import Literal

logger = logging.getLogger(__name__)

TagOp = Literal["add", "remove", "replace"]


# ── AWS ───────────────────────────────────────────────────────────────────────

def bulk_tag_aws(
    access_key_id: str,
    secret_access_key: str,
    resources: list[dict],   # [{resource_id, resource_type, region}]
    tags: dict[str, str],
    operation: TagOp = "add",
) -> dict:
    """Apply tag changes to AWS resources. Returns {ok: [...], failed: [...]}."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    ok: list[str] = []
    failed: list[dict] = []

    # Group by region so we minimise boto3 client creation
    by_region: dict[str, list[dict]] = {}
    for r in resources:
        by_region.setdefault(r.get("region", "us-east-1"), []).append(r)

    def _mk(service, region):
        return boto3.client(
            service,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
        )

    for region, region_resources in by_region.items():
        ec2_ids:   list[str] = []
        arn_list:  list[str] = []
        s3_names:  list[str] = []

        for r in region_resources:
            rid   = r["resource_id"]
            rtype = r["resource_type"]
            if rid.startswith("arn:aws:s3:::"):
                s3_names.append(rid.split(":::")[-1])
            elif rtype in ("ec2_instance", "volume", "snapshot", "nat_gateway"):
                ec2_ids.append(rid)
            elif rid.startswith("arn:aws:"):
                arn_list.append(rid)
            else:
                # Plain ID without ARN — treat as EC2 family
                ec2_ids.append(rid)

        # EC2 tag_resources
        if ec2_ids:
            try:
                ec2 = _mk("ec2", region)
                if operation == "remove":
                    ec2.delete_tags(
                        Resources=ec2_ids,
                        Tags=[{"Key": k} for k in tags],
                    )
                else:
                    ec2.create_tags(
                        Resources=ec2_ids,
                        Tags=[{"Key": k, "Value": v} for k, v in tags.items()],
                    )
                ok.extend(ec2_ids)
            except (BotoCoreError, ClientError) as exc:
                logger.warning("[bulk_tag:aws:%s] EC2 tags: %s", region, exc)
                failed.extend({"id": rid, "error": str(exc)} for rid in ec2_ids)

        # Resource Groups Tagging API (supports arbitrary ARNs)
        if arn_list:
            try:
                tagging = _mk("resourcegroupstaggingapi", region)
                if operation == "remove":
                    tagging.untag_resources(ResourceARNList=arn_list, TagKeys=list(tags.keys()))
                else:
                    if operation == "replace":
                        # Fetch existing tags and replace entirely
                        try:
                            resp = tagging.get_resources(ResourceARNList=arn_list)
                            for rm in resp.get("ResourceTagMappingList", []):
                                arn = rm["ResourceARN"]
                                existing_keys = [t["Key"] for t in rm.get("Tags", [])]
                                if existing_keys:
                                    tagging.untag_resources(
                                        ResourceARNList=[arn],
                                        TagKeys=existing_keys,
                                    )
                        except Exception:
                            pass
                    tagging.tag_resources(ResourceARNList=arn_list, Tags=tags)
                ok.extend(arn_list)
            except (BotoCoreError, ClientError) as exc:
                logger.warning("[bulk_tag:aws:%s] ARN tags: %s", region, exc)
                failed.extend({"id": arn, "error": str(exc)} for arn in arn_list)

        # S3 bucket tagging (merge or replace)
        for bucket in s3_names:
            try:
                s3 = _mk("s3", region)
                if operation == "remove":
                    existing = {}
                    try:
                        existing = {
                            t["Key"]: t["Value"]
                            for t in s3.get_bucket_tagging(Bucket=bucket).get("TagSet", [])
                        }
                    except Exception:
                        pass
                    merged = {k: v for k, v in existing.items() if k not in tags}
                elif operation == "replace":
                    merged = tags
                else:
                    existing = {}
                    try:
                        existing = {
                            t["Key"]: t["Value"]
                            for t in s3.get_bucket_tagging(Bucket=bucket).get("TagSet", [])
                        }
                    except Exception:
                        pass
                    merged = {**existing, **tags}
                s3.put_bucket_tagging(
                    Bucket=bucket,
                    Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in merged.items()]},
                )
                ok.append(f"arn:aws:s3:::{bucket}")
            except Exception as exc:
                logger.warning("[bulk_tag:aws] S3 %s: %s", bucket, exc)
                failed.append({"id": bucket, "error": str(exc)})

    return {"ok": ok, "failed": failed}


# ── Azure ─────────────────────────────────────────────────────────────────────

_ARM_TAGS_API = "2021-04-01"
_ARM_BASE     = "https://management.azure.com"


def _azure_token(tenant_id: str, client_id: str, client_secret: str) -> str:
    from azure.identity import ClientSecretCredential
    credential = ClientSecretCredential(tenant_id, client_id, client_secret)
    return credential.get_token(f"{_ARM_BASE}/.default").token


def bulk_tag_azure(
    tenant_id: str,
    client_id: str,
    client_secret: str,
    subscription_id: str,
    resources: list[dict],   # [{resource_id}] — full ARM resource IDs
    tags: dict[str, str],
    operation: TagOp = "add",
) -> dict:
    """Apply tag changes to Azure resources via ARM tags/default endpoint.

    Uses the resource-provider-agnostic
    PATCH {scope}/providers/Microsoft.Resources/tags/default
    which works for every resource type and every SDK version.
    """
    try:
        import requests as _req
        from azure.identity import ClientSecretCredential  # noqa: F401
    except ImportError:
        return {"ok": [], "failed": [{"id": "*", "error": "azure-identity / requests not installed"}]}

    ok: list[str] = []
    failed: list[dict] = []

    # "Delete" removes the listed keys; "Merge" adds/updates; "Replace" overwrites all
    arm_op = {"add": "Merge", "replace": "Replace", "remove": "Delete"}[operation]

    try:
        token = _azure_token(tenant_id, client_id, client_secret)
    except Exception as exc:
        logger.warning("[bulk_tag:azure] credential: %s", exc)
        return {"ok": [], "failed": [{"id": r["resource_id"], "error": str(exc)} for r in resources]}

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    for r in resources:
        rid = r["resource_id"]
        url = (
            f"{_ARM_BASE}{rid}"
            f"/providers/Microsoft.Resources/tags/default"
            f"?api-version={_ARM_TAGS_API}"
        )
        body = {"operation": arm_op, "properties": {"tags": tags}}
        try:
            resp = _req.patch(url, headers=headers, json=body, timeout=30)
            resp.raise_for_status()
            ok.append(rid)
        except Exception as exc:
            logger.warning("[bulk_tag:azure] %s: %s", rid, exc)
            failed.append({"id": rid, "error": str(exc)})

    return {"ok": ok, "failed": failed}


# ── GCP ───────────────────────────────────────────────────────────────────────

def bulk_tag_gcp(
    service_account_info: dict,
    project_id: str,
    resources: list[dict],   # [{resource_id, resource_type}]
    labels: dict[str, str],  # GCP uses "labels" not "tags"
    operation: TagOp = "add",
) -> dict:
    """Apply label changes to GCP resources (labels are GCP's equivalent of tags)."""
    ok: list[str] = []
    failed: list[dict] = []

    # GCP label keys/values must be lowercase
    normalized = {k.lower(): v.lower() for k, v in labels.items()}

    for r in resources:
        rid   = r["resource_id"]
        rtype = r["resource_type"]
        try:
            _apply_gcp_labels(service_account_info, project_id, rid, rtype, normalized, operation)
            ok.append(rid)
        except Exception as exc:
            logger.warning("[bulk_tag:gcp] %s %s: %s", rtype, rid, exc)
            failed.append({"id": rid, "error": str(exc)})

    return {"ok": ok, "failed": failed}


def _apply_gcp_labels(
    sa_info: dict, project_id: str, resource_id: str, resource_type: str,
    labels: dict[str, str], operation: TagOp,
) -> None:
    import googleapiclient.discovery as discovery
    from google.oauth2 import service_account

    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    credentials = service_account.Credentials.from_service_account_info(sa_info, scopes=scopes)

    if resource_type == "gce_instance":
        compute = discovery.build("compute", "v1", credentials=credentials)
        # resource_id format: "projects/P/zones/Z/instances/NAME" or just instance name
        # We'll attempt to find the instance in each zone if needed
        parts = resource_id.split("/")
        if len(parts) >= 6:
            zone = parts[3]
            name = parts[-1]
        else:
            raise ValueError(f"GCE resource_id format unexpected: {resource_id}")
        existing = compute.instances().get(project=project_id, zone=zone, instance=name).execute()
        current = existing.get("labels", {})
        fingerprint = existing.get("labelFingerprint", "")
        merged = _merge_labels(current, labels, operation)
        compute.instances().setLabels(
            project=project_id, zone=zone, instance=name,
            body={"labels": merged, "labelFingerprint": fingerprint},
        ).execute()

    elif resource_type == "gcs_bucket":
        storage = discovery.build("storage", "v1", credentials=credentials)
        existing = storage.buckets().get(bucket=resource_id, fields="labels").execute()
        current = existing.get("labels") or {}
        merged = _merge_labels(current, labels, operation)
        storage.buckets().patch(bucket=resource_id, body={"labels": merged}).execute()

    elif resource_type == "cloud_function":
        functions = discovery.build("cloudfunctions", "v2", credentials=credentials)
        existing = functions.projects().locations().functions().get(name=resource_id).execute()
        current = existing.get("labels", {})
        merged = _merge_labels(current, labels, operation)
        functions.projects().locations().functions().patch(
            name=resource_id,
            updateMask="labels",
            body={"labels": merged},
        ).execute()

    else:
        raise ValueError(f"GCP label update not implemented for resource type: {resource_type}")


def _merge_labels(current: dict, new: dict, operation: TagOp) -> dict:
    if operation == "add":
        return {**current, **new}
    if operation == "replace":
        return dict(new)
    if operation == "remove":
        return {k: v for k, v in current.items() if k not in new}
    return current
