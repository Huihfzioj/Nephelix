import logging
from dataclasses import dataclass
from typing import Literal, Optional
import uuid

from sqlalchemy.orm import Session as DBSession

from backend.api.core.vault import VaultManager
from backend.api.models.user import OrgMembership, OrgRole, Organization, User

logger = logging.getLogger(__name__)
 
 
@dataclass
class CredentialRequest:
    name: str            # slug, e.g. "prod-github-token"
    value: str           # the actual secret — never stored in our DB
    credential_type: str # one of CREDENTIAL_TYPES
 
 
@dataclass
class CredentialMeta:
    name: str
    credential_type: str
    created_on: Optional[str]
    updated_on: Optional[str]
    enabled: bool
 
 
class CredentialService:
    """
    Enforces who can read/write/delete credentials for an org or personal vault.
    Never touches secret values except to pass them to VaultManager.
    """
 
    def __init__(self, vault_manager: VaultManager, db: DBSession):
        self.vault = vault_manager
        self.db    = db
 
    # ------------------------------------------------------------------
    # Org credentials
    # ------------------------------------------------------------------
 
    def _require_org_role(
        self, user_id: uuid.UUID, org_id: uuid.UUID, minimum_role: OrgRole
    ) -> OrgMembership:
        membership = (
            self.db.query(OrgMembership)
            .filter_by(user_id=user_id, org_id=org_id)
            .first()
        )
        if not membership:
            raise PermissionError("User is not a member of this organization")
        if minimum_role == OrgRole.ADMIN and membership.role != OrgRole.ADMIN:
            raise PermissionError("Admin role required")
        return membership
 
    def _get_org_vault(self, org_id: uuid.UUID) -> str:
        org = self.db.query(Organization).filter_by(id=org_id).first()
        if not org:
            raise ValueError(f"Organization {org_id} not found")
        if not org.vault_name:
            vault_name = self.vault.vault_name_for_org(str(org_id))
            self.vault.provision_vault(vault_name, self.vault._own_tenant_id())
            org.vault_name = vault_name
            self.db.commit()
            logger.info("[credentials] auto-provisioned org vault %s for org %s", vault_name, org_id)
        return org.vault_name
 
    def set_org_credential(
        self,
        actor_id: uuid.UUID,
        org_id: uuid.UUID,
        credential: CredentialRequest,
    ) -> None:
        """Only org admins can write credentials."""
        self._require_org_role(actor_id, org_id, OrgRole.ADMIN)
        vault_name = self._get_org_vault(org_id)
        self.vault.set_secret(
            vault_name,
            credential.name,
            credential.value,
            credential.credential_type,
        )
 
    def list_org_credentials(
        self, actor_id: uuid.UUID, org_id: uuid.UUID
    ) -> list[CredentialMeta]:
        """Both admins and members can list credential names (not values)."""
        self._require_org_role(actor_id, org_id, OrgRole.MEMBER)
        vault_name = self._get_org_vault(org_id)
        raw = self.vault.list_secrets(vault_name)
        return [CredentialMeta(**r) for r in raw]
 
    def delete_org_credential(
        self, actor_id: uuid.UUID, org_id: uuid.UUID, secret_name: str
    ) -> None:
        """Only admins can delete."""
        self._require_org_role(actor_id, org_id, OrgRole.ADMIN)
        vault_name = self._get_org_vault(org_id)
        self.vault.delete_secret(vault_name, secret_name)
 
    def rotate_org_credential(
        self,
        actor_id: uuid.UUID,
        org_id: uuid.UUID,
        secret_name: str,
        new_value: str,
    ) -> None:
        """Only admins can rotate."""
        self._require_org_role(actor_id, org_id, OrgRole.ADMIN)
        vault_name = self._get_org_vault(org_id)
        self.vault.rotate_secret(vault_name, secret_name, new_value)
 
    def get_org_credential_for_pipeline(
        self, org_id: uuid.UUID, secret_name: str
    ) -> str:
        """
        Called by the deployment pipeline (Managed Identity context), not by users.
        Returns the actual value — caller must not log it.
        """
        vault_name = self._get_org_vault(org_id)
        return self.vault.get_secret(vault_name, secret_name)
 
    # ------------------------------------------------------------------
    # Personal credentials (solo users)
    # ------------------------------------------------------------------
 
    def _get_user_vault(self, user_id: uuid.UUID) -> str:
        user = self.db.query(User).filter_by(id=user_id).first()
        if not user:
            raise ValueError(f"User {user_id} not found")
        if not user.personal_vault_name:
            vault_name = self.vault.vault_name_for_user(str(user_id))
            self.vault.provision_vault(vault_name, self.vault._own_tenant_id())
            user.personal_vault_name = vault_name
            self.db.commit()
            logger.info("[credentials] auto-provisioned personal vault %s for user %s", vault_name, user_id)
        return user.personal_vault_name
 
    def set_personal_credential(
        self, user_id: uuid.UUID, credential: CredentialRequest
    ) -> None:
        vault_name = self._get_user_vault(user_id)
        self.vault.set_secret(
            vault_name,
            credential.name,
            credential.value,
            credential.credential_type,
        )
 
    def list_personal_credentials(self, user_id: uuid.UUID) -> list[CredentialMeta]:
        vault_name = self._get_user_vault(user_id)
        raw = self.vault.list_secrets(vault_name)
        return [CredentialMeta(**r) for r in raw]
 
    def delete_personal_credential(
        self, user_id: uuid.UUID, secret_name: str
    ) -> None:
        vault_name = self._get_user_vault(user_id)
        self.vault.delete_secret(vault_name, secret_name)
 
    def get_personal_credential_for_pipeline(
        self, user_id: uuid.UUID, secret_name: str
    ) -> str:
        vault_name = self._get_user_vault(user_id)
        return self.vault.get_secret(vault_name, secret_name)