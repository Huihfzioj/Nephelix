from __future__ import annotations

import uuid
from sqlalchemy.orm import Session

from backend.api.models.finops import AlertDestination, AlertType


class AlertDestinationService:
    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        account_id: uuid.UUID,
        alert_type: AlertType,
        destination: str,
        events: list[str],
    ) -> AlertDestination:
        dest = AlertDestination(
            account_id=account_id,
            type=alert_type,
            destination=destination,
            events=events,
        )
        self.db.add(dest)
        self.db.commit()
        return dest

    def list_for_account(self, account_id: uuid.UUID) -> list[AlertDestination]:
        return (
            self.db.query(AlertDestination)
            .filter_by(account_id=account_id)
            .order_by(AlertDestination.created_at)
            .all()
        )

    def get(self, dest_id: uuid.UUID) -> AlertDestination:
        rec = self.db.query(AlertDestination).filter_by(id=dest_id).first()
        if not rec:
            raise ValueError(f"Alert destination {dest_id} not found")
        return rec

    def toggle(self, dest_id: uuid.UUID) -> AlertDestination:
        rec = self.get(dest_id)
        rec.enabled = not rec.enabled
        self.db.commit()
        return rec

    def delete(self, dest_id: uuid.UUID) -> None:
        rec = self.get(dest_id)
        self.db.delete(rec)
        self.db.commit()
