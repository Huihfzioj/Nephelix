from datetime import datetime
from sqlalchemy import Column, String, Integer, DateTime, Boolean, Text, Index
from backend.api.db.session import Base


class Policy(Base):
    """
    Rego policy stored in the database.
    Metadata lives here; actual .rego code is in Azure Blob Storage.

    DB migration required when first deploying adoption_status:
        ALTER TABLE policies
            ADD COLUMN IF NOT EXISTS adoption_status VARCHAR(50) NOT NULL DEFAULT 'none';
    Values: 'none' | 'pending' | 'org_adopted' | 'rejected'
    """
    __tablename__ = "policies"

    id          = Column(String(36), primary_key=True)
    name        = Column(String(255), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=False)

    org_id      = Column(String(36),  nullable=False, index=True)
    created_by  = Column(String(255), nullable=False)

    provider    = Column(String(50), nullable=False)
    policy_type = Column(String(50), nullable=False, default="opa")
    scope       = Column(String(50), nullable=False, default="user")   # 'user' | 'org'

    blob_path    = Column(String(512), nullable=False)
    blob_version = Column(String(100), nullable=True)

    enabled         = Column(Boolean,     default=True,   nullable=False)
    version         = Column(Integer,     default=1,      nullable=False)
    tags            = Column(String(500), nullable=True)
    adoption_status = Column(String(50),  nullable=False, default="none", server_default="none")

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("idx_org_id_provider", "org_id", "provider"),
        Index("idx_org_id_enabled",  "org_id", "enabled"),
        Index("idx_created_at",      "created_at"),
    )

    def __repr__(self):
        return f"<Policy id={self.id} name={self.name} org_id={self.org_id}>"


class PolicyAdoptionRequest(Base):
    """
    Tracks a member's request to have their policy adopted org-wide.
    Lifecycle: pending → approved | rejected
    After rejection the member can acknowledge (keep personal or delete).
    """
    __tablename__ = "policy_adoption_requests"

    id              = Column(String(36),  primary_key=True)
    policy_id       = Column(String(36),  nullable=False, index=True)
    policy_name     = Column(String(255), nullable=False)
    requester_id    = Column(String(255), nullable=False)
    requester_email = Column(String(255), nullable=False)
    org_id          = Column(String(36),  nullable=False, index=True)

    # 'pending' | 'approved' | 'rejected'
    status          = Column(String(50),  nullable=False, default="pending")
    admin_note      = Column(Text,        nullable=True)

    created_at          = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    reviewed_at         = Column(DateTime, nullable=True)
    reviewed_by         = Column(String(255), nullable=True)
    member_acknowledged = Column(Boolean, default=False, nullable=False)

    def __repr__(self):
        return f"<PolicyAdoptionRequest id={self.id} policy={self.policy_id} status={self.status}>"
