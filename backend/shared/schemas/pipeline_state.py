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
    MONITORING = "monitoring"
    TRACING = "tracing"

class WorkloadType(str, Enum):
    """Classification of service workload characteristics"""
    CPU_BOUND = "cpu_bound"  # Heavy computation, AI/ML, crypto, compression
    IO_BOUND = "io_bound"    # Network/database heavy, API aggregation
    MEMORY_BOUND = "memory_bound"  # Caching, session storage, in-memory processing
    BALANCED = "balanced"  # Typical API service, mixed workload

class ServiceWorkloadProfile(BaseModel):
    """Characterization of a service's computational and resource profile"""
    service_name: str
    workload_type: WorkloadType = WorkloadType.BALANCED
    estimated_qps: float = 0.0  # Queries per second at peak
    in_degree: int = 0  # How many other services depend on this
    out_degree: int = 0  # How many services this depends on
    criticality_score: float = 0.0  # 0-1, higher = more critical to system
    is_bottleneck: bool = False  # Likely bottleneck based on load
    is_hot_path: bool = False  # On critical request path
    recommended_replicas: int = 1
    recommended_cpu: str = "0.25"
    recommended_memory: str = "256Mi"
    notes: str = ""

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
    communication_pattern: str = "sync_http"  # "sync_http", "async_queue", "event_stream", "rpc", "cache"
    avg_latency_ms: float = 0.0  # Expected average latency
    p99_latency_ms: float = 0.0  # 99th percentile latency (burst/worst case)
    request_size_kb: float = 0.0  # Average request payload size
    response_size_kb: float = 0.0  # Average response payload size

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

class StorageSpec(BaseModel):
    """Persistent storage requirements for a service"""
    service_name: str
    mount_path: str  # /data, /var/lib/postgresql, etc.
    size: str = "10Gi"  # Storage size (1Gi, 100Gi, etc.)
    storage_class: str = "standard"  # Storage class name
    access_mode: str = "ReadWriteOnce"  # ReadWriteOnce, ReadWriteMany, ReadOnlyMany
    retention_on_delete: bool = False  # Keep PVC after pod deletion

class ConfigSpec(BaseModel):
    """ConfigMap/Secret configuration for a service"""
    name: str  # Config name
    type: str = "configmap"  # "configmap" or "secret"
    keys: dict[str, str] = Field(default_factory=dict)  # key: value pairs
    mount_path: Optional[str] = None  # If mounted as volume, where to mount
    env_vars: dict[str, str] = Field(default_factory=dict)  # Env vars to inject from this config

class IngressRoute(BaseModel):
    """API gateway/ingress routing rule"""
    path: str  # /api, /graphql, / etc.
    service_name: str  # Service to route to
    service_port: int  # Service port
    protocols: list[str] = Field(default_factory=lambda: ["http"])  # ["http", "https", "grpc"]
    tls_enabled: bool = False
    auth_required: bool = False
    rate_limit_rps: Optional[float] = None  # Requests per second

class DatabaseInitSpec(BaseModel):
    """Database initialization configuration"""
    db_service_name: str  # postgres, mysql, mongodb name from external_services
    init_script_path: str = ""  # Path to init script in repo (migrations/, schema.sql, etc.)
    init_script_content: str = ""  # Inline initialization script
    run_on_startup: bool = True  # Run init job on first deployment
    idempotent: bool = True  # Safe to run multiple times

class SecuritySpec(BaseModel):
    """TLS, mTLS, and security policies"""
    tls_enabled: bool = False
    mtls_enabled: bool = False  # Service-to-service mutual TLS
    certificate_secret: str = ""  # K8s secret name for cert
    certificate_issuer: str = ""  # cert-manager issuer name
    network_policies: list[str] = Field(default_factory=list)  # Ingress/egress rules

class NodeAffinitySpec(BaseModel):
    """Pod scheduling and node affinity"""
    service_name: str
    node_pool: str = ""  # Node pool name/label (e.g., "compute-optimized", "memory-optimized")
    zone_spread: bool = False  # Spread across availability zones
    data_locality: bool = False  # Co-locate with persistent data
    gpu_required: bool = False  # Requires GPU node
    preferred_az: list[str] = Field(default_factory=list)  # ["us-east-1a", "us-east-1b"]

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
    services_workload_profiles: list[ServiceWorkloadProfile] = Field(default_factory=list)  # Workload & criticality analysis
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

    # IaC-specific enhancements (for Terraform/K8s generation)
    storage_specs: list[StorageSpec] = Field(default_factory=list)  # Persistent storage for each service
    config_specs: list[ConfigSpec] = Field(default_factory=list)  # ConfigMaps and Secrets
    ingress_routes: list[IngressRoute] = Field(default_factory=list)  # API gateway routing
    security_specs: SecuritySpec = Field(default_factory=SecuritySpec)  # TLS, mTLS, network policies
    node_affinity_specs: list[NodeAffinitySpec] = Field(default_factory=list)  # Pod scheduling

    # Container registry info
    container_registry: str = ""  # e.g., nephelixacr.azurecr.io
    container_registry_secret: str = ""  # K8s secret name for registry credentials
    image_pull_policy: str = "IfNotPresent"  # IfNotPresent, Always, Never

    # API Gateway / Ingress configuration
    api_gateway_enabled: bool = False
    api_gateway_type: str = ""  # "nginx", "istio", "kong", "aws-alb"
    api_gateway_domain: str = ""

    # Auto-scaling configuration
    enable_hpa: bool = False  # Horizontal Pod Autoscaling
    hpa_target_cpu_percent: int = 80
    hpa_target_memory_percent: int = 70
    hpa_min_replicas: int = 1
    hpa_max_replicas: int = 10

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