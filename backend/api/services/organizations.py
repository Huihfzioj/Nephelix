from __future__ import annotations

import logging
import uuid

from sqlalchemy.orm import Session as DBSession

from backend.api.core.vault import (
    KEY_VAULT_SECRETS_OFFICER_ROLE,
    KEY_VAULT_SECRETS_USER_ROLE,
    VaultManager,
)
from backend.api.models.user import OrgMembership, OrgRole, Organization, User

logger = logging.getLogger(__name__)


class OrgService:
    def __init__(
        self,
        db: DBSession,
        vault_manager: VaultManager,
        tenant_id: str,
    ):
        self.db = db
        self.vault = vault_manager
        self.tenant = tenant_id

    def create_org(self, creator_id: uuid.UUID, name: str, slug: str) -> Organization:
        org = Organization(name=name, slug=slug)
        self.db.add(org)
        self.db.flush()  # get the ID before provisioning vault

        # Provision a dedicated Key Vault for this org
        vault_name = self.vault.vault_name_for_org(str(org.id))
        self.vault.provision_vault(vault_name, self.tenant)
        org.vault_name = vault_name
        self.db.flush()

        # Make creator an admin
        membership = OrgMembership(
            user_id=creator_id, org_id=org.id, role=OrgRole.ADMIN
        )
        self.db.add(membership)
        self.db.commit()

        # Grant creator Key Vault Secrets Officer role on the new vault
        creator = self.db.query(User).filter_by(id=creator_id).first()
        if creator and creator.entra_oid:
            self.vault.assign_role(
                vault_name, creator.entra_oid, KEY_VAULT_SECRETS_OFFICER_ROLE
            )

        logger.info("[org] created org %s with vault %s", slug, vault_name)
        return org

    def invite_member(
        self,
        actor_id: uuid.UUID,
        org_id: uuid.UUID,
        invitee_email: str,
        role: OrgRole,
    ) -> OrgMembership:
        # Only admins can invite
        actor_mem = self.db.query(OrgMembership).filter_by(
            user_id=actor_id, org_id=org_id
        ).first()
        if not actor_mem or actor_mem.role != OrgRole.ADMIN:
            raise PermissionError("Only org admins can invite members")

        invitee = self.db.query(User).filter_by(email=invitee_email).first()
        if not invitee:
            raise ValueError(f"No user found with email {invitee_email}")

        existing = self.db.query(OrgMembership).filter_by(
            user_id=invitee.id, org_id=org_id
        ).first()
        if existing:
            raise ValueError("User is already a member")

        membership = OrgMembership(
            user_id=invitee.id, org_id=org_id,
            role=role, invited_by=actor_id,
        )
        self.db.add(membership)
        self.db.commit()

        # Grant Key Vault role based on org role
        org = self.db.query(Organization).filter_by(id=org_id).first()
        if org and org.vault_name and invitee.entra_oid:
            kv_role = (
                KEY_VAULT_SECRETS_OFFICER_ROLE
                if role == OrgRole.ADMIN
                else KEY_VAULT_SECRETS_USER_ROLE
            )
            self.vault.assign_role(org.vault_name, invitee.entra_oid, kv_role)

        return membership

    def remove_member(
        self, actor_id: uuid.UUID, org_id: uuid.UUID, target_user_id: uuid.UUID
    ) -> None:
        actor_mem = self.db.query(OrgMembership).filter_by(
            user_id=actor_id, org_id=org_id
        ).first()
        if not actor_mem or actor_mem.role != OrgRole.ADMIN:
            raise PermissionError("Only org admins can remove members")

        target_mem = self.db.query(OrgMembership).filter_by(
            user_id=target_user_id, org_id=org_id
        ).first()
        if not target_mem:
            raise ValueError("User is not a member")

        self.db.delete(target_mem)
        self.db.commit()

        # Revoke Key Vault access
        org = self.db.query(Organization).filter_by(id=org_id).first()
        user = self.db.query(User).filter_by(id=target_user_id).first()
        if org and org.vault_name and user and user.entra_oid:
            self.vault.revoke_all_roles(org.vault_name, user.entra_oid)

    def get_org(self, actor_id: uuid.UUID, org_id: uuid.UUID) -> Organization:
        mem = self.db.query(OrgMembership).filter_by(user_id=actor_id, org_id=org_id).first()
        if not mem:
            raise PermissionError("Not a member of this organization")
        org = self.db.query(Organization).filter_by(id=org_id).first()
        if not org:
            raise ValueError("Organization not found")
        return org

    def list_orgs_for_user(self, user_id: uuid.UUID) -> list[Organization]:
        memberships = self.db.query(OrgMembership).filter_by(user_id=user_id).all()
        org_ids = [m.org_id for m in memberships]
        if not org_ids:
            return []
        return self.db.query(Organization).filter(Organization.id.in_(org_ids)).all()

    def list_members(self, actor_id: uuid.UUID, org_id: uuid.UUID) -> list[dict]:
        from backend.api.models.user import User
        mem = self.db.query(OrgMembership).filter_by(user_id=actor_id, org_id=org_id).first()
        if not mem:
            raise PermissionError("Not a member of this organization")
        rows = (
            self.db.query(OrgMembership, User)
            .join(User, User.id == OrgMembership.user_id)
            .filter(OrgMembership.org_id == org_id)
            .all()
        )
        return [
            {"user_id": m.user_id, "email": u.email, "role": m.role, "joined_at": m.joined_at}
            for m, u in rows
        ]

    def change_member_role(
        self,
        actor_id: uuid.UUID,
        org_id: uuid.UUID,
        target_user_id: uuid.UUID,
        new_role: OrgRole,
    ) -> None:
        actor_mem = self.db.query(OrgMembership).filter_by(
            user_id=actor_id, org_id=org_id
        ).first()
        if not actor_mem or actor_mem.role != OrgRole.ADMIN:
            raise PermissionError("Only org admins can change roles")

        target_mem = self.db.query(OrgMembership).filter_by(
            user_id=target_user_id, org_id=org_id
        ).first()
        if not target_mem:
            raise ValueError("User is not a member")

        target_mem.role = new_role
        self.db.commit()

        # Sync Key Vault role
        org = self.db.query(Organization).filter_by(id=org_id).first()
        user = self.db.query(User).filter_by(id=target_user_id).first()
        if org and org.vault_name and user and user.entra_oid:
            self.vault.revoke_all_roles(org.vault_name, user.entra_oid)
            kv_role = (
                KEY_VAULT_SECRETS_OFFICER_ROLE
                if new_role == OrgRole.ADMIN
                else KEY_VAULT_SECRETS_USER_ROLE
            )
            self.vault.assign_role(org.vault_name, user.entra_oid, kv_role)

