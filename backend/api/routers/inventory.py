from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timezone
from typing import Optional

import requests
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.deps import get_finops_service
from backend.finops.service import FinOpsService

router = APIRouter(prefix="/api/v1/inventory", tags=["inventory"])


# ── helpers ───────────────────────────────────────────────────────────────────

def _user_pool_ids(user_id: uuid.UUID, db: Session) -> list[uuid.UUID]:
    from backend.api.models.pools import Pool
    return [p.id for p in db.query(Pool).filter(Pool.user_id == user_id).all()]


def _count_resources(
    user_id: uuid.UUID,
    db: Session,
    pool_id: Optional[uuid.UUID] = None,
    resource_type: Optional[str] = None,
    cloud_type: Optional[str] = None,
) -> int:
    from backend.api.models.pools import ResourcePoolAssignment
    from backend.api.models.cloud import CloudAccount

    pool_ids = [pool_id] if pool_id else _user_pool_ids(user_id, db)
    if not pool_ids:
        return 0

    q = db.query(ResourcePoolAssignment).filter(
        ResourcePoolAssignment.pool_id.in_(pool_ids)
    )
    if resource_type:
        q = q.filter(ResourcePoolAssignment.resource_type == resource_type)
    if cloud_type:
        q = q.join(
            CloudAccount,
            ResourcePoolAssignment.cloud_account_id == CloudAccount.id
        ).filter(CloudAccount.cloud_type == cloud_type)
    return q.count()


def _fire_alert(alert, count: int) -> None:
    from backend.finops.alerts import _send_email, _send_webhook
    subject = f"[Helexia] Count alert fired: {alert.name}"
    body = (
        f"Alert : {alert.name}\n"
        f"Count : {count}\n"
        f"Condition : count {alert.operator} {alert.threshold}\n"
    )
    try:
        if alert.dest_type == "webhook":
            _send_webhook(alert.destination, {
                "alert": alert.name, "count": count, "threshold": alert.threshold,
            })
        elif alert.dest_type == "email":
            _send_email(alert.destination, subject, body)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("[fire_alert] %s: %s", alert.name, exc)


def _apply_tag_filter(q, tag_key: str, tag_op: str, tag_value: Optional[str]):
    """Apply a JSONB tag filter to a ResourcePoolAssignment query."""
    if tag_op == "is_empty":
        q = q.filter(text("NOT (tags ? :k)").bindparams(k=tag_key))
    elif tag_op == "is":
        q = q.filter(text("tags ->> :k = :v").bindparams(k=tag_key, v=tag_value or ""))
    elif tag_op == "is_not":
        q = q.filter(
            text("tags ->> :k IS NULL OR tags ->> :k != :v").bindparams(k=tag_key, v=tag_value or "")
        )
    elif tag_op == "contains":
        q = q.filter(
            text("LOWER(tags ->> :k) LIKE LOWER(:pat)").bindparams(
                k=tag_key, pat=f"%{tag_value or ''}%"
            )
        )
    return q


# ── Resources ─────────────────────────────────────────────────────────────────

@router.get("/resources")
def list_resources(
    pool_id:       Optional[str] = Query(None),
    resource_type: Optional[str] = Query(None),
    cloud_type:    Optional[str] = Query(None),
    search:        Optional[str] = Query(None),
    tag_key:       Optional[str] = Query(None),
    tag_op:        Optional[str] = Query(None, pattern="^(is|is_not|contains|is_empty)$"),
    tag_value:     Optional[str] = Query(None),
    limit:         int           = Query(500, le=2000),
    offset:        int           = Query(0, ge=0),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.pools import Pool, ResourcePoolAssignment
    from backend.api.models.cloud import CloudAccount

    pools = db.query(Pool).filter(Pool.user_id == user_id).all()
    pool_map   = {str(p.id): p for p in pools}
    pool_ids   = [p.id for p in pools]
    if not pool_ids:
        return {"total": 0, "items": []}

    if pool_id:
        try:
            pid = uuid.UUID(pool_id)
        except ValueError:
            raise HTTPException(400, "Invalid pool_id")
        if pid not in pool_ids:
            raise HTTPException(404, "Pool not found")
        filter_pool_ids = [pid]
    else:
        filter_pool_ids = pool_ids

    accounts = db.query(CloudAccount).filter(
        CloudAccount.id.in_(
            db.query(ResourcePoolAssignment.cloud_account_id)
            .filter(ResourcePoolAssignment.pool_id.in_(filter_pool_ids))
            .distinct()
        )
    ).all()
    account_map = {str(a.id): a for a in accounts}

    q = db.query(ResourcePoolAssignment).filter(
        ResourcePoolAssignment.pool_id.in_(filter_pool_ids)
    )
    if resource_type:
        q = q.filter(ResourcePoolAssignment.resource_type == resource_type)
    if cloud_type:
        ct_account_ids = [str(a.id) for a in accounts if a.cloud_type.value == cloud_type]
        q = q.filter(ResourcePoolAssignment.cloud_account_id.in_(ct_account_ids))
    if search:
        pattern = f"%{search}%"
        q = q.filter(
            (ResourcePoolAssignment.resource_name.ilike(pattern)) |
            (ResourcePoolAssignment.resource_id.ilike(pattern))
        )
    if tag_key and tag_op:
        q = _apply_tag_filter(q, tag_key, tag_op, tag_value)

    # Fetch all matching rows then deduplicate by (account_id, resource_id) so a
    # resource that belongs to both a parent pool and a child pool appears only once.
    from collections import defaultdict
    all_rows = q.order_by(ResourcePoolAssignment.assigned_at.desc()).all()

    groups: dict[tuple, list] = defaultdict(list)
    for r in all_rows:
        groups[(str(r.cloud_account_id), r.resource_id)].append(r)

    grouped = list(groups.values())
    total   = len(grouped)

    items = []
    for assignments in grouped[offset: offset + limit]:
        primary = assignments[0]
        acct    = account_map.get(str(primary.cloud_account_id))

        pools_for_resource = []
        seen_pool_ids: set[str] = set()
        for a in assignments:
            pid_str = str(a.pool_id)
            if pid_str in seen_pool_ids:
                continue
            seen_pool_ids.add(pid_str)
            p = pool_map.get(pid_str)
            if p:
                pools_for_resource.append({
                    "id":    pid_str,
                    "name":  p.name,
                    "color": p.color or "#6366f1",
                })

        items.append({
            "id":             str(primary.id),
            "assignment_ids": [str(a.id) for a in assignments],
            "pools":          pools_for_resource,
            "resource_id":    primary.resource_id,
            "resource_type":  primary.resource_type,
            "resource_name":  primary.resource_name or primary.resource_id,
            "account_alias":  acct.alias if acct else "—",
            "cloud_type":     acct.cloud_type.value if acct else "—",
            "assigned_by":    primary.assigned_by,
            "cost_usd":       primary.cost_usd,
            "tags":           primary.tags or {},
            "assigned_at":    primary.assigned_at.isoformat() if primary.assigned_at else None,
        })
    return {"total": total, "items": items}


# ── Bulk tag ──────────────────────────────────────────────────────────────────

class BulkTagBody(BaseModel):
    assignment_ids: list[uuid.UUID]
    tags:           dict[str, str]
    operation:      str = "add"   # "add" | "remove" | "replace"


@router.post("/resources/bulk-tag")
def bulk_tag_resources(
    body:    BulkTagBody,
    user_id: uuid.UUID      = Depends(get_current_user_id),
    fo_svc:  FinOpsService  = Depends(get_finops_service),
    db:      Session        = Depends(get_db),
):
    """Apply tag/label changes to multiple resources across any cloud provider."""
    from backend.api.models.pools import Pool, ResourcePoolAssignment
    from backend.api.models.cloud import CloudAccount, CloudType

    if body.operation not in ("add", "remove", "replace"):
        raise HTTPException(400, "operation must be add, remove, or replace")

    # Load assignments that belong to this user
    user_pool_ids = _user_pool_ids(user_id, db)
    assignments = (
        db.query(ResourcePoolAssignment)
        .filter(
            ResourcePoolAssignment.id.in_(body.assignment_ids),
            ResourcePoolAssignment.pool_id.in_(user_pool_ids),
        )
        .all()
    )
    if not assignments:
        raise HTTPException(404, "No matching assignments found")

    # Group by cloud account
    acct_ids = {a.cloud_account_id for a in assignments}
    accounts = {
        a.id: a
        for a in db.query(CloudAccount).filter(CloudAccount.id.in_(acct_ids)).all()
    }

    results: dict[str, list] = {"ok": [], "failed": []}

    for acct_id, acct in accounts.items():
        acct_assignments = [a for a in assignments if a.cloud_account_id == acct_id]
        try:
            creds = fo_svc._load_credentials(acct)
        except Exception as exc:
            for a in acct_assignments:
                results["failed"].append({"id": a.resource_id, "error": f"credentials: {exc}"})
            continue

        resource_list = [
            {
                "resource_id":   a.resource_id,
                "resource_type": a.resource_type,
                "region":        (a.tags or {}).get("region", "us-east-1"),
            }
            for a in acct_assignments
        ]

        try:
            if acct.cloud_type == CloudType.AWS:
                from backend.finops.tagging.apply import bulk_tag_aws
                r = bulk_tag_aws(
                    creds["access_key_id"],
                    creds["secret_access_key"],
                    resource_list,
                    body.tags,
                    body.operation,  # type: ignore[arg-type]
                )
            elif acct.cloud_type == CloudType.AZURE:
                from backend.finops.tagging.apply import bulk_tag_azure
                r = bulk_tag_azure(
                    creds["tenant_id"],
                    creds["client_id"],
                    creds["client_secret"],
                    creds.get("subscription_id", ""),
                    resource_list,
                    body.tags,
                    body.operation,  # type: ignore[arg-type]
                )
            elif acct.cloud_type == CloudType.GCP:
                from backend.finops.tagging.apply import bulk_tag_gcp
                r = bulk_tag_gcp(
                    creds,
                    creds.get("project_id", ""),
                    resource_list,
                    body.tags,
                    body.operation,  # type: ignore[arg-type]
                )
            else:
                r = {"ok": [], "failed": [{"id": "*", "error": "unsupported cloud type"}]}

            results["ok"].extend(r.get("ok", []))
            results["failed"].extend(r.get("failed", []))

            # Update cached tags in DB for successfully tagged resources
            ok_ids = set(r.get("ok", []))
            for a in acct_assignments:
                if a.resource_id in ok_ids or str(a.resource_id) in ok_ids:
                    current = dict(a.tags or {})
                    if body.operation == "add":
                        current.update(body.tags)
                    elif body.operation == "replace":
                        current = dict(body.tags)
                    elif body.operation == "remove":
                        for k in body.tags:
                            current.pop(k, None)
                    a.tags = current

        except Exception as exc:
            for a in acct_assignments:
                results["failed"].append({"id": a.resource_id, "error": str(exc)})

    db.commit()
    return {
        "tagged":  len(results["ok"]),
        "failed":  len(results["failed"]),
        "details": results,
    }


# ── CSV export ────────────────────────────────────────────────────────────────

@router.get("/export")
def export_csv(
    pool_id:       Optional[str] = Query(None),
    resource_type: Optional[str] = Query(None),
    cloud_type:    Optional[str] = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    """Download the full resource inventory as CSV."""
    data = list_resources(
        pool_id=pool_id, resource_type=resource_type, cloud_type=cloud_type,
        search=None, tag_key=None, tag_op=None, tag_value=None,
        limit=10000, offset=0, user_id=user_id, db=db,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "pools", "resource_id", "resource_type", "resource_name",
        "account", "cloud_type", "assigned_by", "monthly_cost_usd", "tags", "assigned_at",
    ])
    for r in data["items"]:
        pool_names = " / ".join(p["name"] for p in r.get("pools", []))
        writer.writerow([
            pool_names, r["resource_id"], r["resource_type"],
            r["resource_name"], r["account_alias"], r["cloud_type"],
            r["assigned_by"], r["cost_usd"] or "",
            "; ".join(f"{k}={v}" for k, v in (r.get("tags") or {}).items()),
            r["assigned_at"] or "",
        ])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=resource_inventory.csv"},
    )


# ── Saved views ───────────────────────────────────────────────────────────────

class ViewCreate(BaseModel):
    name:        str
    description: Optional[str] = None
    filters:     list[dict]    = []


@router.get("/views")
def list_views(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.views import SavedView
    views = db.query(SavedView).filter(SavedView.user_id == user_id).all()
    return [
        {
            "id":          str(v.id),
            "name":        v.name,
            "description": v.description,
            "filters":     v.filters,
            "created_at":  v.created_at.isoformat(),
        }
        for v in views
    ]


@router.post("/views", status_code=201)
def create_view(
    body:    ViewCreate,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.views import SavedView
    v = SavedView(user_id=user_id, name=body.name,
                  description=body.description, filters=body.filters)
    db.add(v)
    db.commit()
    db.refresh(v)
    return {"id": str(v.id), "name": v.name, "description": v.description,
            "filters": v.filters, "created_at": v.created_at.isoformat()}


@router.delete("/views/{view_id}", status_code=204)
def delete_view(
    view_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.views import SavedView
    v = db.query(SavedView).filter_by(id=view_id, user_id=user_id).first()
    if not v:
        raise HTTPException(404, "View not found")
    db.delete(v)
    db.commit()


# ── Resource count alerts ─────────────────────────────────────────────────────

class CountAlertCreate(BaseModel):
    name:          str
    resource_type: Optional[str]      = None
    cloud_type:    Optional[str]      = None
    pool_id:       Optional[uuid.UUID] = None
    threshold:     int
    operator:      str                = "gt"
    destination:   str
    dest_type:     str                = "email"


@router.get("/alerts")
def list_count_alerts(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.views import ResourceCountAlert
    alerts = db.query(ResourceCountAlert).filter(
        ResourceCountAlert.user_id == user_id
    ).all()
    return [
        {
            "id":            str(a.id),
            "name":          a.name,
            "resource_type": a.resource_type,
            "cloud_type":    a.cloud_type,
            "pool_id":       str(a.pool_id) if a.pool_id else None,
            "threshold":     a.threshold,
            "operator":      a.operator,
            "destination":   a.destination,
            "dest_type":     a.dest_type,
            "enabled":       a.enabled,
            "last_count":    a.last_count,
            "last_checked":  a.last_checked.isoformat() if a.last_checked else None,
            "last_fired":    a.last_fired.isoformat() if a.last_fired else None,
        }
        for a in alerts
    ]


@router.post("/alerts", status_code=201)
def create_count_alert(
    body:    CountAlertCreate,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session   = Depends(get_db),
):
    from backend.api.models.views import ResourceCountAlert
    a = ResourceCountAlert(
        user_id=user_id, name=body.name, resource_type=body.resource_type,
        cloud_type=body.cloud_type, pool_id=body.pool_id,
        threshold=body.threshold, operator=body.operator,
        destination=body.destination, dest_type=body.dest_type,
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    return {
        "id":            str(a.id),
        "name":          a.name,
        "resource_type": a.resource_type,
        "cloud_type":    a.cloud_type,
        "pool_id":       str(a.pool_id) if a.pool_id else None,
        "threshold":     a.threshold,
        "operator":      a.operator,
        "destination":   a.destination,
        "dest_type":     a.dest_type,
        "enabled":       a.enabled,
        "last_count":    a.last_count,
        "last_checked":  None,
        "last_fired":    None,
    }


@router.delete("/alerts/{alert_id}", status_code=204)
def delete_count_alert(
    alert_id: uuid.UUID,
    user_id:  uuid.UUID = Depends(get_current_user_id),
    db:       Session   = Depends(get_db),
):
    from backend.api.models.views import ResourceCountAlert
    a = db.query(ResourceCountAlert).filter_by(id=alert_id, user_id=user_id).first()
    if not a:
        raise HTTPException(404, "Alert not found")
    db.delete(a)
    db.commit()


@router.post("/alerts/{alert_id}/check")
def check_count_alert(
    alert_id: uuid.UUID,
    user_id:  uuid.UUID = Depends(get_current_user_id),
    db:       Session   = Depends(get_db),
):
    """Manually trigger a count check for one alert and fire if threshold met."""
    from backend.api.models.views import ResourceCountAlert

    a = db.query(ResourceCountAlert).filter_by(id=alert_id, user_id=user_id).first()
    if not a:
        raise HTTPException(404, "Alert not found")

    count = _count_resources(user_id, db, a.pool_id, a.resource_type, a.cloud_type)
    triggered = {
        "gt":  count >  a.threshold,
        "lt":  count <  a.threshold,
        "gte": count >= a.threshold,
        "lte": count <= a.threshold,
    }.get(a.operator, False)

    a.last_count   = count
    a.last_checked = datetime.now(timezone.utc)
    if triggered:
        _fire_alert(a, count)
        a.last_fired = datetime.now(timezone.utc)
    db.commit()

    return {"count": count, "threshold": a.threshold, "triggered": triggered}
