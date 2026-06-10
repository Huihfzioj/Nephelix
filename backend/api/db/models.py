from datetime import datetime
from sqlalchemy import Column, String, Integer, Float, DateTime, Boolean, Text, Index
from backend.api.db.session import Base


class PipelineRun(Base):
    """
    A deployment-pipeline run started from the wizard / API.

    Row is created the moment a run_id is minted (POST /pipeline/run) so the
    dashboard can show it immediately, and is updated through the run's
    lifecycle (stage / status / progress).  The generated artifacts
    (Dockerfiles, K8s manifests, Terraform) are uploaded to Azure Blob
    Storage; `artifacts_blob_prefix` points at the folder that holds them.

    DB migration is handled in db.session._run_migrations (CREATE TABLE IF
    NOT EXISTS) for existing deployments.
    """
    __tablename__ = "pipeline_runs"

    id              = Column(String(36), primary_key=True)          # the run_id
    repo_url        = Column(String(1024), nullable=False)
    repository_name = Column(String(255), nullable=False)

    org_id          = Column(String(36),  nullable=True, index=True)
    user_id         = Column(String(255), nullable=False, default="api_user")

    cloud_provider  = Column(String(50),  nullable=False, default="aws")

    # Lifecycle. status vocabulary mirrors the in-memory store:
    #   pending / running / completed / failed / blocked
    #   awaiting_architecture_approval / awaiting_approval / resuming
    status          = Column(String(50),  nullable=False, default="pending", index=True)
    stage           = Column(String(100), nullable=False, default="queued")
    progress        = Column(Integer,     nullable=False, default=0)

    cost_estimate   = Column(Float,       nullable=True)
    error           = Column(Text,        nullable=True)

    # Where the run's artifacts live in blob storage, and how many were saved.
    artifacts_blob_prefix = Column(String(512), nullable=True)
    artifact_count        = Column(Integer,     nullable=False, default=0)

    # Observability/deploy outcome, persisted so deployed infrastructure can be
    # listed + torn down later (the Terraform remote state survives the run).
    #   deployment_status: None | live | rolled_back | failed | dry_run | destroying
    #   state_backend_ref: pointer to the run's tfstate (for a later destroy)
    #   deployment_error:  last deploy/teardown error (e.g. a failed destroy),
    #                      shown in the Deployments view so failures are diagnosable
    deployment_status = Column(String(50),  nullable=True, index=True)
    state_backend_ref = Column(String(512), nullable=True)
    deployment_error  = Column(Text,        nullable=True)
    # JSON: {cluster_name, resource_group_name, app_url, app_reachable} — lets
    # the live-health endpoint reach the cluster + the UI show the app URL after
    # a restart (the in-memory report is gone by then).
    deployment_outputs = Column(Text, nullable=True)

    created_at   = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at   = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_pipeline_org_status", "org_id", "status"),
        Index("idx_pipeline_created_at", "created_at"),
    )

    def __repr__(self):
        return f"<PipelineRun id={self.id} status={self.status} repo={self.repository_name}>"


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
