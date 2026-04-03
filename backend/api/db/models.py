from datetime import datetime
from sqlalchemy import Column, String, Integer, DateTime, Boolean, Text, ARRAY, Index
from backend.api.db.session import Base

class Policy(Base):
    """
    Rego policy stored in the database.
    
    Metadata is stored here; actual .rego code is in Azure Blob Storage.
    """
    __tablename__ = "policies"

    id = Column(String(36), primary_key=True)
    name = Column(String(255), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=False)
    
    # Organization and user tracking
    org_id = Column(String(36), nullable=False, index=True)
    created_by = Column(String(255), nullable=False)
    
    # Policy configuration
    provider = Column(String(50), nullable=False)  # aws, azure, gcp
    policy_type = Column(String(50), nullable=False, default="opa")  # opa, custom, etc.
    scope = Column(String(50), nullable=False, default="global")  # global, org, user
    
    # Azure Blob Storage reference
    blob_path = Column(String(512), nullable=False)  # Path in blob storage: e.g., "policies/aws/cost-optimization.rego"
    blob_version = Column(String(100), nullable=True)  # Blob version ID for versioning
    
    # Management
    enabled = Column(Boolean, default=True, nullable=False)
    version = Column(Integer, default=1, nullable=False)
    tags = Column(String(500), nullable=True)  # Comma-separated tags
    
    # Timestamps
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    
    # Indexes for efficient querying
    __table_args__ = (
        Index("idx_org_id_provider", "org_id", "provider"),
        Index("idx_org_id_enabled", "org_id", "enabled"),
        Index("idx_created_at", "created_at"),
    )

    def __repr__(self):
        return f"<Policy id={self.id} name={self.name} org_id={self.org_id}>"
