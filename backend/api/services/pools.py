from __future__ import annotations

import re
import uuid
from typing import Optional

from sqlalchemy.orm import Session

from backend.api.models.pools import Pool, PoolAssignmentRule, ResourcePoolAssignment


class PoolService:
    def __init__(self, db: Session):
        self.db = db

    # ── Pool CRUD ─────────────────────────────────────────────────────────

    def list_pools(
        self,
        *,
        user_id: Optional[uuid.UUID] = None,
        org_id: Optional[uuid.UUID] = None,
    ) -> list[Pool]:
        q = self.db.query(Pool)
        if org_id:
            q = q.filter(Pool.org_id == org_id)
        elif user_id:
            q = q.filter(Pool.user_id == user_id)
        return q.order_by(Pool.created_at).all()

    def get_pool(self, pool_id: uuid.UUID) -> Pool:
        p = self.db.query(Pool).filter_by(id=pool_id).first()
        if not p:
            raise ValueError(f"Pool {pool_id} not found")
        return p

    def create_pool(
        self,
        name: str,
        *,
        user_id: Optional[uuid.UUID] = None,
        org_id: Optional[uuid.UUID] = None,
        description: Optional[str] = None,
        parent_id: Optional[uuid.UUID] = None,
        monthly_budget_usd: Optional[float] = None,
        daily_budget_usd: Optional[float] = None,
        total_budget_usd: Optional[float] = None,
        color: str = "#6366f1",
    ) -> Pool:
        pool = Pool(
            name=name,
            user_id=user_id,
            org_id=org_id,
            description=description,
            parent_id=parent_id,
            monthly_budget_usd=monthly_budget_usd,
            daily_budget_usd=daily_budget_usd,
            total_budget_usd=total_budget_usd,
            color=color,
        )
        self.db.add(pool)
        self.db.commit()
        self.db.refresh(pool)
        return pool

    def update_pool(self, pool_id: uuid.UUID, **kwargs) -> Pool:
        pool = self.get_pool(pool_id)
        for k, v in kwargs.items():
            setattr(pool, k, v)
        self.db.commit()
        self.db.refresh(pool)
        return pool

    def delete_pool(self, pool_id: uuid.UUID) -> None:
        pool = self.get_pool(pool_id)
        self.db.delete(pool)
        self.db.commit()

    # ── Assignment rules ──────────────────────────────────────────────────

    def list_rules(self, pool_id: uuid.UUID) -> list[PoolAssignmentRule]:
        return (
            self.db.query(PoolAssignmentRule)
            .filter_by(pool_id=pool_id)
            .order_by(PoolAssignmentRule.priority)
            .all()
        )

    def create_rule(
        self,
        pool_id: uuid.UUID,
        rule_type: str,
        *,
        tag_key: Optional[str] = None,
        tag_value: Optional[str] = None,
        account_id: Optional[uuid.UUID] = None,
        cloud_type: Optional[str] = None,
        name_pattern: Optional[str] = None,
        priority: int = 100,
    ) -> PoolAssignmentRule:
        rule = PoolAssignmentRule(
            pool_id=pool_id,
            rule_type=rule_type,
            tag_key=tag_key,
            tag_value=tag_value,
            account_id=account_id,
            cloud_type=cloud_type,
            name_pattern=name_pattern,
            priority=priority,
        )
        self.db.add(rule)
        self.db.commit()
        self.db.refresh(rule)
        return rule

    def delete_rule(self, rule_id: uuid.UUID) -> None:
        r = self.db.query(PoolAssignmentRule).filter_by(id=rule_id).first()
        if not r:
            raise ValueError(f"Rule {rule_id} not found")
        self.db.delete(r)
        self.db.commit()

    # ── Resource assignments ──────────────────────────────────────────────

    def list_assignments(self, pool_id: uuid.UUID) -> list[ResourcePoolAssignment]:
        return self.db.query(ResourcePoolAssignment).filter_by(pool_id=pool_id).all()

    def assign_resource(
        self,
        pool_id: uuid.UUID,
        cloud_account_id: uuid.UUID,
        resource_id: str,
        resource_type: str,
        resource_name: Optional[str] = None,
        cost_usd: Optional[float] = None,
        assigned_by: str = "manual",
        tags: Optional[dict] = None,
    ) -> ResourcePoolAssignment:
        self.db.query(ResourcePoolAssignment).filter_by(
            cloud_account_id=cloud_account_id,
            resource_id=resource_id,
        ).delete()

        assignment = ResourcePoolAssignment(
            pool_id=pool_id,
            cloud_account_id=cloud_account_id,
            resource_id=resource_id,
            resource_type=resource_type,
            resource_name=resource_name,
            cost_usd=cost_usd,
            assigned_by=assigned_by,
            tags=tags or {},
        )
        self.db.add(assignment)
        self.db.commit()
        self.db.refresh(assignment)
        return assignment

    def remove_assignment(self, assignment_id: uuid.UUID) -> None:
        a = self.db.query(ResourcePoolAssignment).filter_by(id=assignment_id).first()
        if not a:
            raise ValueError(f"Assignment {assignment_id} not found")
        self.db.delete(a)
        self.db.commit()

    # ── Chargeback report ─────────────────────────────────────────────────

    def chargeback_report(
        self,
        *,
        user_id: Optional[uuid.UUID] = None,
        org_id: Optional[uuid.UUID] = None,
    ) -> list[dict]:
        from datetime import date
        pools = self.list_pools(user_id=user_id, org_id=org_id)
        today = date.today()
        days_in_month = (date(today.year, today.month % 12 + 1, 1) - date(today.year, today.month, 1)).days if today.month < 12 else 31
        days_elapsed = today.day

        report = []
        for pool in pools:
            assignments = self.list_assignments(pool.id)
            total = round(sum(a.cost_usd or 0.0 for a in assignments), 2)
            rules = self.list_rules(pool.id)

            budget_pct = None
            if pool.monthly_budget_usd and pool.monthly_budget_usd > 0:
                budget_pct = round(total / pool.monthly_budget_usd * 100, 1)

            # Estimate average daily spend from monthly total
            daily_avg = round(total / days_elapsed, 2) if days_elapsed > 0 else 0.0

            # Constraint violations
            violations: list[dict] = []
            if pool.daily_budget_usd and pool.daily_budget_usd > 0 and daily_avg > pool.daily_budget_usd:
                violations.append({
                    "type": "daily_budget",
                    "limit_usd": pool.daily_budget_usd,
                    "actual_usd": daily_avg,
                    "message": f"Avg daily spend ${daily_avg:.2f} exceeds limit ${pool.daily_budget_usd:.2f}",
                })
            if pool.total_budget_usd and pool.total_budget_usd > 0 and total > pool.total_budget_usd:
                violations.append({
                    "type": "total_budget",
                    "limit_usd": pool.total_budget_usd,
                    "actual_usd": total,
                    "message": f"Total spend ${total:.2f} exceeds limit ${pool.total_budget_usd:.2f}",
                })

            report.append({
                "pool_id": str(pool.id),
                "name": pool.name,
                "description": pool.description,
                "parent_id": str(pool.parent_id) if pool.parent_id else None,
                "color": pool.color,
                "monthly_budget_usd": pool.monthly_budget_usd,
                "daily_budget_usd": pool.daily_budget_usd,
                "total_budget_usd": pool.total_budget_usd,
                "total_cost_usd": total,
                "daily_avg_usd": daily_avg,
                "budget_pct": budget_pct,
                "resource_count": len(assignments),
                "rule_count": len(rules),
                "constraint_violations": violations,
                "resources": [
                    {
                        "assignment_id": str(a.id),
                        "resource_id": a.resource_id,
                        "resource_type": a.resource_type,
                        "resource_name": a.resource_name,
                        "cost_usd": a.cost_usd,
                        "assigned_by": a.assigned_by,
                    }
                    for a in assignments
                ],
            })
        return report

    # ── Auto-assign from orphaned resources ───────────────────────────────

    def auto_assign_from_report(
        self,
        cloud_account_id: uuid.UUID,
        cloud_type: str,
        orphans: list,
        *,
        user_id: Optional[uuid.UUID] = None,
        org_id: Optional[uuid.UUID] = None,
    ) -> int:
        pools = self.list_pools(user_id=user_id, org_id=org_id)
        all_rules: list[tuple[Pool, PoolAssignmentRule]] = []
        for pool in pools:
            for rule in self.list_rules(pool.id):
                all_rules.append((pool, rule))
        all_rules.sort(key=lambda x: x[1].priority)

        count = 0
        for orphan in orphans:
            matched = self._match_rule(all_rules, cloud_account_id, cloud_type, orphan)
            if matched:
                self.assign_resource(
                    matched.id,
                    cloud_account_id,
                    resource_id=orphan.resource_id,
                    resource_type=orphan.resource_type,
                    resource_name=orphan.name,
                    cost_usd=orphan.estimated_monthly_cost_usd,
                    assigned_by="auto",
                )
                count += 1
        return count

    def _match_rule(
        self,
        all_rules: list[tuple],
        account_id: uuid.UUID,
        cloud_type: str,
        resource,
    ) -> Optional[Pool]:
        for pool, rule in all_rules:
            if rule.rule_type == "account" and str(rule.account_id) == str(account_id):
                return pool
            if rule.rule_type == "cloud_type" and rule.cloud_type == cloud_type:
                return pool
            if rule.rule_type == "name_pattern" and rule.name_pattern:
                try:
                    if re.search(rule.name_pattern, getattr(resource, "name", ""), re.IGNORECASE):
                        return pool
                except re.error:
                    pass
        return None
