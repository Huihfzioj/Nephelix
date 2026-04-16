from __future__ import annotations
from typing import Any, Optional, Annotated
from pydantic import BaseModel, Field
from enum import Enum
from operator import add

#-----------Enums-----------
class ArchitectureType(str, Enum):
    MONOLITH = "monolith"
    MICROSERVICES = "microservices"
    SERVERLESS = "serverless"
    STATIC = "static"
    UNKNOWN = "unknown"

class DeploymentStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    DEPLOYING = "deploying"
    LIVE = "live"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"

class CloudProvider(str, Enum):
    AWS = "aws"
    GCP = "gcp"
    AZURE = "azure"

class ExternalServiceType(str, Enum):
    DATABASE = "database"
    CACHE = "cache"
    QUEUE = "queue"
    STORAGE = "storage"
    EMAIL = "email"
    SEARCH = "search"

class ExternalService(BaseModel):
    """An external dependency the app connects to at runtime
    Detected from imports, compose files or config files"""
    type: ExternalServiceType
    name: str
    version: str = ""

class ServiceEdge(BaseModel):
    """Communication edge between two services in a microservices architecture"""
    service_from: str  # Source service name
    service_to: str    # Target service name
    protocol: str      # "http", "grpc", "kafka", "rabbitmq", "redis", etc.
    frequency_per_sec: float = 0.0
    data_size_kb: float = 0.0
    is_critical: bool = False  # If this service fails, whole system fails

class ServiceInfo(BaseModel):
    """Represents one deployable unit inside the repo.
    If the app is monolith, then the whole app is considered one service."""
    name: str
    path: str # Relative path from repo root
    language: str
    framework: str = ""
    entry_point: str = ""
    start_command: str = ""
    build_command: str = ""
    build_output_dir: str = ""
    exposed_ports: list[int] = Field(default_factory=list)
    dependencies: dict[str, str] = Field(default_factory=dict)
#-----------Agent outputs-----------

class PipelineConfig(BaseModel):
    """User-defined at pipeline invocation"""
    enable_transformation : bool = False # only runs if True and monolith
    enable_migration : bool = False
    enable_finops : bool = True
    enable_qa : bool = True
    preferred_cloud : Optional[CloudProvider] = None
    policy_profile : str = "standard" # strict | standard | minimal
    custom_policies:  list[str]        = Field(default_factory=list)

class ArchitectureReport(BaseModel):
    """Output of the code analyzer agent"""
    languages: list[str] = Field(default_factory=list)
    primary_language: str = ""
    frameworks: dict[str, str] = Field(default_factory=dict)
    package_managers: dict[str, str] = Field(default_factory=dict)
    runtime_versions: dict[str, str] = Field(default_factory=dict)
    architecture_type: ArchitectureType = ArchitectureType.UNKNOWN
    services: list[ServiceInfo] = Field(default_factory=list)
    services_edges: list[ServiceEdge] = Field(default_factory=list)  # Inter-service communication
    dependencies: dict[str, Any] = Field(default_factory=dict)  # dependency name : version or nested structure
    required_env_vars: list[str] = Field(default_factory=list)
    Optional_env_vars: list[str] = Field(default_factory=list)
    exposed_ports: list[int] = Field(default_factory=list)
    external_services: list[ExternalService] = Field(default_factory=list)
    entry_point: str = ""
    start_command: str = ""
    build_command: str = ""
    build_output_dir: str = ""
    # Health check (k8s)
    health_endpoint: Optional[str] = None
    health_port: int = 0 # 0 = same as first exposed port
    test_command: Optional[str] = None
    test_framework: Optional[str] = None
    # Existing IaC hints
    has_dockerfile: bool = False
    has_compose: bool = False
    has_helm_chart: bool = False
    has_terraform: bool = False
    build_tool:        str       = ""
    min_replicas:      int       = 1
    min_cpu:           str       = "0.25"
    min_memory:        str       = "256Mi"
    ci_cd_platform:    str       = ""
    ci_cd_config_path: str       = ""
    deployment_target: str       = ""
    base_image:        str       = ""
    dockerfile_path:   str       = ""
    compose_path:      str       = ""
    healthcheck_path:  str       = ""
    volume_mounts:     list[str] = Field(default_factory=list)

class TransformationReport(BaseModel):
    """Output of transformation Agent"""
    service_boundaries: list[dict[str, Any]] = Field(default_factory=list)
    api_contracts: list[dict[str, Any]] = Field(default_factory=list)
    migration_notes: str = ""

class IaCOutput(BaseModel):
    """Output of IaC Generator Agent"""
    dockerfile: str = ""
    k8s_manifests: dict[str, str] = Field(default_factory=dict)
    helm_chart: dict[str, str] = Field(default_factory=dict)
    terraform_script: str = ""
    validation_passed: bool = False

class AuditReport(BaseModel):
    """Output of Security & Compliance Agent"""
    findings: list[dict[str, Any]] = Field(default_factory=list)
    compliance_passed: bool = False
    critical_count: int = 0
    high_count: int = 0
    fixable_findings:    list[dict]      = Field(default_factory=list)
    unfixable_findings:  list[dict]      = Field(default_factory=list)
    common_findings:     list[dict] = Field(default_factory=list)
    exhausted:           bool            = False

class TestReport(BaseModel):
    """Output of QA & Test Generation Agent"""
    unit_tests: dict[str, str] = Field(default_factory=dict)
    integration_tests: dict[str, str] = Field(default_factory=dict)
    coverage_percent: float = 0.0
    all_tests_passed: bool = False

class CloudSelection(BaseModel):
    """Output of Cloud Selector Agent"""
    recommended: CloudProvider = CloudProvider.AZURE
    scores: dict[str, str] = Field(default_factory=dict)
    justification: str = ""

class AgentLog(BaseModel):
    """Single log entry written by each node"""
    agent: str
    status: str # started | completed | failed | skipped
    message: str = ""
    duration_s: float = 0.0
# The AgentLog should be a reduced version of the full log and the full log should be persisted
class PipelineState(BaseModel):
    """The state carried through every langggraph node"""
    #-----------Identity-----------
    run_id: str
    user_id: str
    repo_url: str
    config: PipelineConfig = Field(default_factory=PipelineConfig)
    status: DeploymentStatus = DeploymentStatus.PENDING
    #-----------Agent outputs-----------
    architecture_report: Optional[ArchitectureReport] = None
    source_security_report: Optional[AuditReport] = None
    transformation_report: Optional[TransformationReport] = None
    iac_output: Optional[IaCOutput] = None
    audit_report: Optional[AuditReport] = None
    test_report: Optional[TestReport] = None
    cloud_selection: Optional[CloudSelection] = None
    #-----------GitOps-----------
    git_branch: str = ""
    pr_url: str = ""
    pr_id: str = ""
    pr_approved: bool = False
    #-----------Traceability-----------
    logs: Annotated[list[AgentLog], add] = Field(default_factory=list)
    error: Optional[str] = None
    #-----------IaC generation retry tracking-----------
    iac_generation_attempts: int = 0
    iac_max_attempts: int = 3
    iac_exhausted: bool = False
    #-----------Sandbox lifecycle-----------
    vcs_adapter: Optional[Any] = None  # Active sandbox context for parallel branch access
    sandbox_created: bool = False
    class Config:
        use_enum_values = True