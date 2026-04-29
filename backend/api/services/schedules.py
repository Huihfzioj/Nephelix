from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from backend.api.models.finops import PowerSchedule

logger = logging.getLogger(__name__)


class ScheduleService:
    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        account_id: uuid.UUID,
        name: str,
        start_time: str | None,
        stop_time: str | None,
        days_of_week: list[int],
        tz: str,
        resource_tag_key: str | None,
        resource_tag_val: str | None,
    ) -> PowerSchedule:
        sched = PowerSchedule(
            account_id=account_id,
            name=name,
            start_time=start_time,
            stop_time=stop_time,
            days_of_week=days_of_week,
            timezone=tz,
            resource_tag_key=resource_tag_key,
            resource_tag_val=resource_tag_val,
        )
        self.db.add(sched)
        self.db.commit()
        return sched

    def list_for_account(self, account_id: uuid.UUID) -> list[PowerSchedule]:
        return (
            self.db.query(PowerSchedule)
            .filter_by(account_id=account_id)
            .order_by(PowerSchedule.created_at)
            .all()
        )

    def get(self, schedule_id: uuid.UUID) -> PowerSchedule:
        rec = self.db.query(PowerSchedule).filter_by(id=schedule_id).first()
        if not rec:
            raise ValueError(f"Schedule {schedule_id} not found")
        return rec

    def update(self, schedule_id: uuid.UUID, **kwargs) -> PowerSchedule:
        rec = self.get(schedule_id)
        for k, v in kwargs.items():
            if hasattr(rec, k):
                setattr(rec, k, v)
        self.db.commit()
        return rec

    def delete(self, schedule_id: uuid.UUID) -> None:
        rec = self.get(schedule_id)
        self.db.delete(rec)
        self.db.commit()

    def execute_due(self, account_id: uuid.UUID, creds: dict, cloud_type: str) -> list[str]:
        """
        Check all enabled schedules for this account and start/stop instances
        whose schedule window matches the current time. Returns a log of actions taken.
        """
        from backend.finops.scheduler import apply_schedule
        schedules = self.list_for_account(account_id)
        actions: list[str] = []
        now = datetime.now(timezone.utc)

        for sched in schedules:
            if not sched.enabled:
                continue
            action = apply_schedule(sched, now, creds, cloud_type)
            if action:
                actions.append(action)

        return actions
