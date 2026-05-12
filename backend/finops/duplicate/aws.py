from __future__ import annotations

import logging
from collections import defaultdict

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from backend.shared.schemas.finops import DuplicateAnalysis, DuplicateGroup, DuplicateObject

logger = logging.getLogger(__name__)

# Approximate S3 storage pricing $/GB/month (us-east-1)
_STORAGE_PRICES: dict[str, float] = {
    "STANDARD":            0.023,
    "STANDARD_IA":         0.0125,
    "ONEZONE_IA":          0.01,
    "GLACIER":             0.004,
    "GLACIER_IR":          0.004,
    "DEEP_ARCHIVE":        0.00099,
    "INTELLIGENT_TIERING": 0.023,
    "REDUCED_REDUNDANCY":  0.024,
}

_BYTES_PER_GB      = 1024 ** 3
_MAX_OBJECTS_PER_BUCKET = 50_000  # cap per bucket to bound scan time
_TOP_GROUPS        = 20


def analyze_duplicates(access_key_id: str, secret_access_key: str) -> DuplicateAnalysis:
    s3 = boto3.client(
        "s3",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
    )

    try:
        buckets = s3.list_buckets().get("Buckets", [])
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[duplicate:aws] list_buckets: %s", exc)
        return _empty()

    # etag → list of objects sharing that hash
    etag_map: defaultdict[str, list[DuplicateObject]] = defaultdict(list)

    for bucket in buckets:
        bname = bucket["Name"]
        try:
            location = (
                s3.get_bucket_location(Bucket=bname).get("LocationConstraint")
                or "us-east-1"
            )
            s3r   = boto3.client(
                "s3",
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                region_name=location,
            )
            count = 0
            pager = s3r.get_paginator("list_objects_v2")
            done  = False
            for page in pager.paginate(Bucket=bname):
                for obj in page.get("Contents", []):
                    etag = obj.get("ETag", "").strip('"')
                    # Multipart ETags contain a dash (e.g. "abc123-4") and are
                    # not directly comparable across objects — skip them.
                    if not etag or "-" in etag:
                        continue
                    size = obj.get("Size", 0)
                    if size == 0:
                        continue
                    sc = obj.get("StorageClass", "STANDARD") or "STANDARD"
                    etag_map[etag].append(DuplicateObject(
                        bucket=bname,
                        key=obj["Key"],
                        size_bytes=size,
                        storage_class=sc,
                        last_modified=obj["LastModified"].isoformat(),
                    ))
                    count += 1
                    if count >= _MAX_OBJECTS_PER_BUCKET:
                        done = True
                        break
                if done:
                    break
        except (BotoCoreError, ClientError) as exc:
            logger.debug("[duplicate:aws] bucket %s: %s", bname, exc)

    groups: list[DuplicateGroup] = []
    total_wasted_bytes = 0
    total_waste_usd    = 0.0

    for etag, objects in etag_map.items():
        if len(objects) < 2:
            continue
        size         = objects[0].size_bytes
        wasted_bytes = size * (len(objects) - 1)
        sc           = objects[0].storage_class
        price        = _STORAGE_PRICES.get(sc, 0.023)
        waste_usd    = round((wasted_bytes / _BYTES_PER_GB) * price, 6)
        total_wasted_bytes += wasted_bytes
        total_waste_usd    += waste_usd
        groups.append(DuplicateGroup(
            etag=etag,
            size_bytes=size,
            object_count=len(objects),
            wasted_bytes=wasted_bytes,
            estimated_monthly_waste_usd=waste_usd,
            objects=objects,
        ))

    groups.sort(key=lambda g: g.wasted_bytes, reverse=True)

    return DuplicateAnalysis(
        total_duplicate_groups=len(groups),
        total_wasted_bytes=total_wasted_bytes,
        estimated_monthly_waste_usd=round(total_waste_usd, 2),
        top_groups=groups[:_TOP_GROUPS],
    )


def _empty() -> DuplicateAnalysis:
    return DuplicateAnalysis(
        total_duplicate_groups=0,
        total_wasted_bytes=0,
        estimated_monthly_waste_usd=0.0,
        top_groups=[],
    )
