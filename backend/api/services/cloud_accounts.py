from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session as DBSession

from backend.api.core.vault import VaultManager
from backend.api.models.cloud import CloudAccount, CloudAccountStatus, CloudType
from backend.api.models.user import OrgMembership, OrgRole, Organization, User
from backend.finops.cloud_validators import (
    CredentialValidationError,
    validate_aws,
    validate_azure,
    validate_gcp,
    validate_kubernetes,
)

logger = logging.getLogger(__name__)


def _secret_name(account_id: uuid.UUID) -> str:
    return f"cloud-acct-{account_id}"


class CloudAccountService:
    def __init__(self, vault: VaultManager, db: DBSession):
        self.vault = vault
        self.db = db

    # ------------------------------------------------------------------
    # Permission / vault helpers
    # ------------------------------------------------------------------

    def _require_admin(self, user_id: uuid.UUID, org_id: uuid.UUID) -> None:
        mem = self.db.query(OrgMembership).filter_by(user_id=user_id, org_id=org_id).first()
        if not mem:
            raise PermissionError("Not a member of this organization")
        if mem.role != OrgRole.ADMIN:
            raise PermissionError("Admin role required to manage cloud accounts")

    def _require_member(self, user_id: uuid.UUID, org_id: uuid.UUID) -> None:
        mem = self.db.query(OrgMembership).filter_by(user_id=user_id, org_id=org_id).first()
        if not mem:
            raise PermissionError("Not a member of this organization")

    def _org_vault(self, org_id: uuid.UUID) -> str:
        org = self.db.query(Organization).filter_by(id=org_id).first()
        if not org:
            raise ValueError(f"Organization {org_id} not found")
        if not org.vault_name:
            vault_name = self.vault.vault_name_for_org(str(org_id))
            self.vault.provision_vault(vault_name, self.vault._own_tenant_id())
            org.vault_name = vault_name
            self.db.commit()
            logger.info("[cloud_accounts] auto-provisioned org vault %s for org %s", vault_name, org_id)
        return org.vault_name

    def _user_vault(self, user_id: uuid.UUID) -> str:
        user = self.db.query(User).filter_by(id=user_id).first()
        if not user:
            raise ValueError(f"User {user_id} not found")
        if not user.personal_vault_name:
            vault_name = self.vault.vault_name_for_user(str(user_id))
            self.vault.provision_vault(vault_name, self.vault._own_tenant_id())
            user.personal_vault_name = vault_name
            self.db.commit()
            logger.info("[cloud_accounts] auto-provisioned personal vault %s for user %s", vault_name, user_id)
        return user.personal_vault_name

    # ------------------------------------------------------------------
    # Org-scoped accounts
    # ------------------------------------------------------------------

    def register(
        self,
        actor_id: uuid.UUID,
        org_id: uuid.UUID,
        alias: str,
        cloud_type: CloudType,
        credentials: dict,
    ) -> CloudAccount:
        """
        Validate credentials against the cloud, then store them in the org's
        Key Vault and persist the account record. Raises CredentialValidationError
        on invalid credentials. Requires org admin.
        """
        self._require_admin(actor_id, org_id)
        vault_name = self._org_vault(org_id)
        return self._do_register(
            vault_name=vault_name,
            actor_id=actor_id,
            alias=alias,
            cloud_type=cloud_type,
            credentials=credentials,
            org_id=org_id,
            user_id=None,
        )

    def list_accounts(self, actor_id: uuid.UUID, org_id: uuid.UUID) -> list[CloudAccount]:
        self._require_member(actor_id, org_id)
        return (
            self.db.query(CloudAccount)
            .filter_by(org_id=org_id)
            .order_by(CloudAccount.created_at)
            .all()
        )

    def get_account(
        self, actor_id: uuid.UUID, org_id: uuid.UUID, account_id: uuid.UUID
    ) -> CloudAccount:
        self._require_member(actor_id, org_id)
        record = self.db.query(CloudAccount).filter_by(id=account_id, org_id=org_id).first()
        if not record:
            raise ValueError("Cloud account not found")
        return record

    def validate_account(
        self, actor_id: uuid.UUID, org_id: uuid.UUID, account_id: uuid.UUID
    ) -> CloudAccount:
        self._require_admin(actor_id, org_id)
        record = self.get_account(actor_id, org_id, account_id)
        vault_name = self._org_vault(org_id)
        return self._do_validate(record, vault_name)

    def delete_account(
        self, actor_id: uuid.UUID, org_id: uuid.UUID, account_id: uuid.UUID
    ) -> None:
        self._require_admin(actor_id, org_id)
        record = self.get_account(actor_id, org_id, account_id)
        self._do_delete(record, self._org_vault(org_id))
        logger.info("[cloud_accounts] deleted org account %s", account_id)

    # ------------------------------------------------------------------
    # Personal accounts (users without an org)
    # ------------------------------------------------------------------

    def register_personal(
        self,
        user_id: uuid.UUID,
        alias: str,
        cloud_type: CloudType,
        credentials: dict,
    ) -> CloudAccount:
        """
        Same flow as register() but scoped to the user's personal vault
        rather than an org vault. No membership check needed — the user
        owns their personal vault by definition.
        """
        vault_name = self._user_vault(user_id)
        return self._do_register(
            vault_name=vault_name,
            actor_id=user_id,
            alias=alias,
            cloud_type=cloud_type,
            credentials=credentials,
            org_id=None,
            user_id=user_id,
        )

    def list_personal_accounts(self, user_id: uuid.UUID) -> list[CloudAccount]:
        return (
            self.db.query(CloudAccount)
            .filter_by(user_id=user_id, org_id=None)
            .order_by(CloudAccount.created_at)
            .all()
        )

    def get_personal_account(
        self, user_id: uuid.UUID, account_id: uuid.UUID
    ) -> CloudAccount:
        record = self.db.query(CloudAccount).filter_by(
            id=account_id, user_id=user_id, org_id=None
        ).first()
        if not record:
            raise ValueError("Cloud account not found")
        return record

    def validate_personal_account(
        self, user_id: uuid.UUID, account_id: uuid.UUID
    ) -> CloudAccount:
        record = self.get_personal_account(user_id, account_id)
        vault_name = self._user_vault(user_id)
        return self._do_validate(record, vault_name)

    def delete_personal_account(self, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
        record = self.get_personal_account(user_id, account_id)
        self._do_delete(record, self._user_vault(user_id))
        logger.info("[cloud_accounts] deleted personal account %s for user %s", account_id, user_id)

    def set_budget(
        self,
        user_id: uuid.UUID,
        account_id: uuid.UUID,
        budget_usd: float | None,
        daily_budget_usd: float | None = ...,
        alert_threshold_pct: float | None = ...,
    ) -> CloudAccount:
        record = self.get_personal_account(user_id, account_id)
        if budget_usd is not ...: record.monthly_budget_usd = budget_usd
        if daily_budget_usd is not ...: record.daily_budget_usd = daily_budget_usd
        if alert_threshold_pct is not ...: record.alert_threshold_pct = alert_threshold_pct
        self.db.commit()
        return record

    def set_org_budget(
        self,
        actor_id: uuid.UUID,
        org_id: uuid.UUID,
        account_id: uuid.UUID,
        budget_usd: float | None,
        daily_budget_usd: float | None = ...,
        alert_threshold_pct: float | None = ...,
    ) -> CloudAccount:
        self._require_admin(actor_id, org_id)
        record = self.get_account(actor_id, org_id, account_id)
        if budget_usd is not ...: record.monthly_budget_usd = budget_usd
        if daily_budget_usd is not ...: record.daily_budget_usd = daily_budget_usd
        if alert_threshold_pct is not ...: record.alert_threshold_pct = alert_threshold_pct
        self.db.commit()
        return record

    # ------------------------------------------------------------------
    # Shared implementation
    # ------------------------------------------------------------------

    def _do_register(
        self,
        vault_name: str,
        actor_id: uuid.UUID,
        alias: str,
        cloud_type: CloudType,
        credentials: dict,
        org_id: uuid.UUID | None,
        user_id: uuid.UUID | None,
    ) -> CloudAccount:
        # Validate first — never store credentials we know are wrong
        info = self._validate_credentials(cloud_type, credentials)

        record = CloudAccount(
            org_id=org_id,
            user_id=user_id,
            created_by=actor_id,
            alias=alias,
            cloud_type=cloud_type,
            credentials_ref="",  # set after flush gives us the UUID
            account_id=info["account_id"],
            status=CloudAccountStatus.ACTIVE,
            last_validated_at=datetime.now(timezone.utc),
        )
        self.db.add(record)
        self.db.flush()

        secret_name = _secret_name(record.id)
        self.vault.set_secret(
            vault_name,
            secret_name,
            json.dumps(credentials),
            credential_type="generic",
            tags={"cloud_type": cloud_type.value, "account_id": info["account_id"]},
        )

        record.credentials_ref = secret_name
        self.db.commit()
        scope = f"org={org_id}" if org_id else f"user={user_id}"
        logger.info("[cloud_accounts] registered %s account '%s' for %s", cloud_type, alias, scope)
        return record

    def _do_validate(self, record: CloudAccount, vault_name: str) -> CloudAccount:
        raw = self.vault.get_secret(vault_name, record.credentials_ref)
        credentials = json.loads(raw)
        try:
            info = self._validate_credentials(record.cloud_type, credentials)
            record.status = CloudAccountStatus.ACTIVE
            record.error_message = None
            record.account_id = info["account_id"]
        except CredentialValidationError as exc:
            record.status = CloudAccountStatus.INVALID
            record.error_message = str(exc)
            logger.warning("[cloud_accounts] validation failed for account %s: %s", record.id, exc)
        record.last_validated_at = datetime.now(timezone.utc)
        self.db.commit()
        return record

    def _do_delete(self, record: CloudAccount, vault_name: str) -> None:
        try:
            self.vault.delete_secret(vault_name, record.credentials_ref)
        except Exception as exc:
            logger.warning(
                "[cloud_accounts] could not delete Key Vault secret '%s': %s",
                record.credentials_ref, exc,
            )
        self.db.delete(record)
        self.db.commit()

    def _validate_credentials(self, cloud_type: CloudType, credentials: dict) -> dict:
        if cloud_type == CloudType.AWS:
            return validate_aws(
                access_key_id=credentials["access_key_id"],
                secret_access_key=credentials["secret_access_key"],
            )
        if cloud_type == CloudType.AZURE:
            return validate_azure(
                client_id=credentials["client_id"],
                client_secret=credentials["client_secret"],
                tenant_id=credentials["tenant_id"],
                subscription_id=credentials["subscription_id"],
            )
        if cloud_type == CloudType.GCP:
            return validate_gcp(
                service_account_json=credentials["service_account_json"],
                project_id=credentials["project_id"],
            )
        if cloud_type == CloudType.KUBERNETES:
            return validate_kubernetes(credentials)
        raise ValueError(f"Unknown cloud type: {cloud_type}")
