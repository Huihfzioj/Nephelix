from __future__ import annotations
from typing import Any, Optional
from pydantic import BaseModel, Field, model_validator
from enum import Enum

from backend.shared.schemas.finops import IaCCostEstimate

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
    BLOCKED = "blocked"          # terminated by a security policy decision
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
    # Managed third-party API (Stripe, OpenAI, Twilio, …).  Distinct from
    # the self-hostable categories above: it is NEVER self-hosted as a
    # StatefulSet — it only needs API-key/secret wiring.  Produced when an
    # operator confirms an `InferredExternalSaaS` in the wizard.
    EXTERNAL_API = "external_api"

class WorkloadType(str, Enum):
    """Classification of service workload characteristics"""
    CPU_BOUND = "cpu_bound"  # Heavy computation, AI/ML, crypto, compression
    IO_BOUND = "io_bound"    # Network/database heavy, API aggregation
    MEMORY_BOUND = "memory_bound"  # Caching, session storage, in-memory processing
    BALANCED = "balanced"  # Typical API service, mixed workload


class ServiceKind(str, Enum):
    """How a service should actually be deployed.

    `SERVICE` is today's default — a long-running container that exposes
    ports.  Every other value tells the architecture_proposer and
    iac_generator to select a different compute platform (Lambda, K8s
    CronJob, S3+CloudFront, SageMaker endpoint, …) instead of treating
    the unit as a container service.  `MOBILE_CLIENT` / `DESKTOP_CLIENT`
    mark services that should be excluded from infra generation entirely.
    """
    SERVICE          = "service"
    STATIC_SITE      = "static_site"
    SSR_APP          = "ssr_app"
    FUNCTION         = "function"
    CRON_JOB         = "cron_job"
    BATCH_JOB        = "batch_job"
    WEBSOCKET        = "websocket"
    GRPC             = "grpc"
    ML_INFERENCE     = "ml_inference"
    WORKER           = "worker"
    MOBILE_CLIENT    = "mobile_client"
    DESKTOP_CLIENT   = "desktop_client"


class SecretsBackend(str, Enum):
    """The secrets-management system the application code expects at runtime."""
    NONE                 = "none"
    AWS_SECRETS_MANAGER  = "aws_secrets_manager"
    AWS_SSM              = "aws_ssm"
    AZURE_KEY_VAULT      = "azure_key_vault"
    GCP_SECRET_MANAGER   = "gcp_secret_manager"
    HASHICORP_VAULT      = "vault"


class RuntimeSignals(BaseModel):
    """Cross-cutting hints about how a service actually runs, used by the
    architecture_proposer to pick instance class, ingress shape, and
    cost-shaping decisions.  All fields default to False/empty so the
    absence of a signal is unambiguous."""
    needs_gpu:              bool      = False
    gpu_kind:               str       = ""    # "nvidia-t4" / "a100" / ""
    long_lived_connections: bool      = False
    sticky_sessions:        bool      = False
    egress_heavy:           bool      = False
    spot_eligible:          bool      = False
    model_files:            list[str] = Field(default_factory=list)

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
    Detected from imports, compose files, config files, or env-var
    naming conventions (POSTGRES_*, REDIS_*, KAFKA_*, …)."""
    type: ExternalServiceType
    name: str
    version: str = ""
    # Concrete engine/flavour where the broad `type` isn't enough for IaC
    # synthesis — e.g. type=DATABASE subtype="postgres" picks the Terraform
    # resource (aws_db_instance engine, azurerm_postgresql_*, Cloud SQL …).
    # Empty when only the category is known.
    subtype: str = ""
    # How this dependency was detected ("spring-config", "env-prefix:PG*",
    # "import", "compose").  Aids debugging + operator review.
    source: str = ""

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

class CodeAnalysis(BaseModel):
    """SCIP-derived structural facts about a service's source code.

    Populated by the Phase 2 indexer (scip-python / scip-typescript /
    scip-go / scip-java) and the host-side fact resolver.  Empty when
    SCIP didn't run successfully for this service.
    """
    language:               str = ""
    files_indexed:          int = 0
    indexer_duration_ms:    int = 0
    own_package:            str = ""               # auto-detected from defs
    primary_entry_module:   Optional[str] = None    # best Dockerfile-CMD candidate
    entry_modules:          list[str] = Field(default_factory=list)
    external_packages:      list[str] = Field(default_factory=list)
    dead_deps:              list[str] = Field(default_factory=list)
    import_edge_count:      int = 0
    call_graph_edges:       int = 0
    cloud_sdk_call_count:   int = 0
    # Shape-A cross-service edge signal (Phase 2): RPC-client type names
    # this service references — e.g. `ProductCatalogServiceStub` (Python
    # gRPC), `CartServiceClient` (Go gRPC), `RecommendationServiceGrpc`
    # (Java).  SCIP-resolved at the symbol level (not text-matched), so
    # variable-indirected calls like `grpc.Dial(svc.ProductCatalogServiceAddr)`
    # produce the signal even when semgrep's `$TARGET` capture is empty.
    # The host edge resolver maps these to target service names by
    # stripping the type suffix and fuzzy-matching against `{service.name}`.
    rpc_client_symbols:     list[str] = Field(default_factory=list)
    # Shape-B/D cross-service edge signal: class-like external symbols
    # grouped by their source package — { package: [ClassName, ...] }.
    # The host edge resolver correlates each package against the
    # `own_package` of every OTHER service in the report; a match means
    # "this service imports a type defined inside that other service",
    # which is a strong tight-coupling signal (monorepo shared types,
    # vendored client SDKs, proto-generated stubs whose namespace lives
    # in the producer service's tree).  Catches edges that semgrep and
    # the route_finder miss because the call doesn't have a literal URL.
    foreign_class_refs:     dict[str, list[str]] = Field(default_factory=dict)
    # Shape-E pub/sub topic edges: topic-name string literals appearing
    # in publish/subscribe contexts.  Format: { topic: {role, file, line} }
    # where role ∈ {"pub", "sub", "both"}.  Host correlates publishers ↔
    # subscribers of the same topic across services to derive directed
    # messaging edges.  Cheap to collect (regex over source files); high
    # precision because it requires the SAME topic on both ends.
    topic_constants:        dict[str, dict] = Field(default_factory=dict)
    # Per-service dependency-install diagnostics.  The Phase-2 indexer
    # runs `pip install --target` / `go mod download` / `mvn dep:resolve`
    # / `npm install` before SCIP itself, because scip-* resolvers need
    # the deps to be importable to attribute symbols.  When this step
    # fails or skips, SCIP returns near-empty data and downstream Shape
    # A/B/D cross-service detectors starve.  These two fields surface
    # what happened so the failure mode is debuggable without re-running
    # the pipeline:
    #   dep_install_duration_ms : wall-clock time spent on the dep step
    #   dep_install_summary     : free-text status from the sandbox.
    #     Examples: "pip ok (target=/repo/src/X/.scip_pyenv)",
    #               "go mod timeout (90s)", "java toolchain missing: mvn",
    #               "no-pyreq" (no requirements file present), "npm exit 1: ..."
    dep_install_duration_ms: int = 0
    dep_install_summary:    str = ""


class DockerfileFacts(BaseModel):
    """Parsed from an existing Dockerfile when one ships in the repo.

    Authoritative source for `base_image`, `exposed_ports`, and runtime
    `CMD`/`ENTRYPOINT` when present.  Empty when no Dockerfile detected.
    """
    base_image:    str = ""        # last FROM (runtime stage for multi-stage)
    builder_image: str = ""        # first FROM if multi-stage
    is_multistage: bool = False
    stages:        list[dict[str, str]] = Field(default_factory=list)
    exposed_ports: list[int] = Field(default_factory=list)
    workdir:       str = ""
    user:          str = ""        # empty = root
    healthcheck:   str = ""
    cmd:           str = ""        # normalized exec OR shell form → flat string
    entrypoint:    str = ""
    env:           dict[str, str] = Field(default_factory=dict)
    args:          dict[str, str] = Field(default_factory=dict)


class MessagingEndpoint(BaseModel):
    """One side of a pub/sub topic — either a publisher or a subscriber."""
    service: str               # service name
    file:    str = ""
    line:    int = 0


class MessagingTopic(BaseModel):
    """A pub/sub topic with both sides listed.

    Pub/sub edges (Kafka, RabbitMQ, NATS, SQS) decouple producer from
    consumer via a topic name, so a single A→B edge doesn't fit.
    Modeling per-topic with explicit publishers + subscribers means:
      * one entry per topic for the synthesizer to provision
      * both sides visible at a glance for multi-service repos
      * NetworkPolicy generation: allow publishers→broker AND
        broker→subscribers from one source of truth
      * topic-level metadata (retention, partitions) attaches naturally
    """
    topic:        str
    protocol:     str                              # kafka, rabbitmq, nats, sqs, pubsub
    publishers:   list[MessagingEndpoint] = Field(default_factory=list)
    subscribers:  list[MessagingEndpoint] = Field(default_factory=list)
    # Unmatched endpoints — publisher with no known consumer, or consumer
    # with no known producer.  Useful signal: an orphan publisher likely
    # means there's a service outside the repo we don't index.
    orphan_endpoints: list[MessagingEndpoint] = Field(default_factory=list)


class UnresolvedEdge(BaseModel):
    """Edge finding the resolver couldn't map to a known service.

    Surfaced so the synthesizer / operator can see what was detected
    but not auto-routed — usually external APIs (Stripe, OpenAI),
    placeholder env vars, or fully dynamic addresses.

    Includes EVERY hint the resolver had so the operator (or LLM
    follow-up) can act on it:
      attempted_hostname: literal hostname we parsed (if any)
      attempted_env_var:  env-var name we extracted (if any)
      closest_match:      best fuzzy-match candidate even if below threshold,
                          so the operator can confirm or override
    """
    from_service:       Optional[str] = None  # `from` is reserved Python keyword
    raw_value:          str = ""
    protocol:           str = ""
    file:               str = ""
    line:               int = 0
    # Resolver-attempt hints — added in Phase 4 schema refactor.
    attempted_hostname: Optional[str] = None
    attempted_env_var:  Optional[str] = None
    closest_match:      Optional[str] = None  # best non-confident fuzzy candidate


# category → ExternalServiceType for operator-confirmed SaaS promotion.
# Categories with a provisionable analogue map to it (so the iac generator
# wires them like any other external dep); everything else maps to
# EXTERNAL_API — a managed API that is never self-hosted, only secret-wired.
_SAAS_CATEGORY_TO_TYPE: dict[str, ExternalServiceType] = {
    "email":         ExternalServiceType.EMAIL,
    "storage":       ExternalServiceType.STORAGE,
    "search":        ExternalServiceType.SEARCH,
    "queue":         ExternalServiceType.QUEUE,
    "database":      ExternalServiceType.DATABASE,
    "observability": ExternalServiceType.MONITORING,
}


class InferredExternalSaaS(BaseModel):
    """LLM annotation of an EXISTING UnresolvedEdge — strictly inferred,
    NOT a deterministic fact.  Kept in a separate field so the
    100%-precision report is never polluted; the synthesizer treats
    these as advisory (a managed SaaS dependency needs no provisioned
    infra).  `raw_value` anchors the annotation to the UnresolvedEdge
    it explains — the Layer-3 check rejects any entry whose anchor
    isn't an actual unresolved edge.
    """
    raw_value:    str                       # anchor: must match a real UnresolvedEdge
    from_service: Optional[str] = None
    provider:     str = "unknown"           # e.g. stripe, openai, twilio, sendgrid
    category:     str = "unknown"           # payment|ai|email|sms|observability|storage|auth|cdn|other|unknown
    managed:      bool = True               # SaaS => managed, nothing to provision
    confidence:   str = "low"               # low|medium|high (advisory only)
    source:       str = "llm-inferred"

    def to_external_service(self) -> "ExternalService":
        """Convert an operator-CONFIRMED inference into a deterministic
        `ExternalService`.  Provenance is preserved via
        `source='llm-confirmed'` so downstream can distinguish promoted
        entries from purely deterministic ones."""
        svc_type = _SAAS_CATEGORY_TO_TYPE.get(
            (self.category or "").lower(), ExternalServiceType.EXTERNAL_API,
        )
        return ExternalService(
            type=svc_type,
            name=self.provider or (self.raw_value[:60] or "external-api"),
            subtype=(self.provider or "").lower(),
            source="llm-confirmed",
        )


class ReviewEnvVarSuggestion(BaseModel):
    """LLM SUGGESTION for an ambiguous `review` env var's bucket.

    The deterministic `review_env_vars` list (fail-safe → Secret) is
    NEVER changed by this — it stays the authority for synthesis.  This
    is purely an advisory hint the frontend shows so the USER can
    confirm/override secret-vs-config before deployment.  `name` must
    echo a var that is actually in `review_env_vars` (Layer-3 anchor).
    """
    name:             str
    suggested_bucket: str = "secret"          # "secret" | "config" (fail-safe: secret)
    reason:           str = ""
    confidence:       str = "low"             # low|medium|high (advisory only)
    source:           str = "llm-inferred"


class ServiceInfo(BaseModel):
    """Represents one deployable unit inside the repo.
    If the app is monolith, then the whole app is considered one service."""
    name: str
    path: str # Relative path from repo root
    language: str
    framework: str = ""
    runtime_version: str = ""
    entry_point: str = ""
    start_command: str = ""
    build_command: str = ""
    build_output_dir: str = ""
    exposed_ports: list[int] = Field(default_factory=list)
    health_port: int = 0
    health_endpoint: str = ""

    # Package-manager dependencies (npm name→version, pip name→version, etc.).
    # Real packages only — analyzer outputs live in their own typed fields.
    dependencies: dict[str, str] = Field(default_factory=dict)

    # ── Analyzer outputs (typed; replaces the old `__scip__`/`__dockerfile__`
    # JSON-stringified-into-dependencies hack) ───────────────────────────────
    code_analysis:    Optional[CodeAnalysis]    = None  # Phase 2 (SCIP)
    dockerfile_facts: Optional[DockerfileFacts] = None  # Phase 3+ (existing Dockerfile)

    # ── Deployment shape (Phase 0 / Service-Kind work) ───────────────────────
    # `kind` defaults to SERVICE so today's behaviour (long-running container)
    # is unchanged until a resolver flips it. Downstream agents key off this
    # to pick the right compute platform (Lambda, CronJob, S3+CF, …) and to
    # exclude mobile/desktop clients from infra generation entirely.
    kind:             ServiceKind   = ServiceKind.SERVICE
    schedule:         str           = ""  # cron expression (CRON_JOB only)
    handler:          str           = ""  # "module:func" (FUNCTION only)
    runtime_signals:  RuntimeSignals = Field(default_factory=RuntimeSignals)
    # IAM actions inferred from cloud-SDK call sites detected in this
    # service's source.  Populated by the cloud_sdk_resolver (Phase 2).
    iam_actions:      list[str]     = Field(default_factory=list)
    # Resolved image repo path on the target registry (ECR/ACR/GAR/…).
    # Populated by the registry planner (Phase 2 / Track L).
    container_registry_repo: str    = ""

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

class RouteInfo(BaseModel):
    """A single HTTP route DEFINED by a service (Phase 6A).

    Extracted from framework route declarations (FastAPI/Flask decorators,
    Spring @*Mapping, Express app.get, Gin r.GET, …).  Drives real Ingress
    paths and readiness/liveness probe paths instead of topology guesses.
    """
    service_name: str
    method: str = "any"          # get/post/put/... or "any"
    path: str                    # cleaned absolute path, prefixes joined
    file: str = ""
    line: int = 0
    is_health: bool = False      # matches /health, /healthz, /actuator/health…
    # False when SCIP shows the file isn't wired into the import graph
    # (orphan/example/dead route) — synthesizer should skip for Ingress.
    registered: bool = True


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

class NodeSize(str, Enum):
    SMALL  = "small"   # Azure: Standard_B2s  | AWS: t3.small   | GCP: e2-small
    MEDIUM = "medium"  # Azure: Standard_D4s_v3 | AWS: t3.medium | GCP: e2-medium
    LARGE  = "large"   # Azure: Standard_D8s_v3 | AWS: t3.large  | GCP: e2-standard-4

class PipelineConfig(BaseModel):
    """User-defined at pipeline invocation"""
    enable_finops : bool = True
    # Optional monthly budget (USD) for the generated infrastructure. When
    # set, the FinOps agent flags the Infracost estimate as over/under budget.
    monthly_budget_usd : Optional[float] = None
    preferred_cloud : Optional[CloudProvider] = None
    # IDs of the org's custom OPA policies the user selected (in the wizard)
    # to enforce on THIS run. When non-empty, the iac_security agent evaluates
    # exactly these (scoped to the run's org_id + cloud provider); when empty
    # it falls back to the org's enabled-by-default policies.
    custom_policies:  list[str]        = Field(default_factory=list)
    # Cloud deployment parameters
    cloud_region:         str      = ""               # e.g. "eastus", "us-east-1", "europe-west1"
    node_size:            NodeSize = NodeSize.MEDIUM
    high_availability:    bool     = False            # multi-AZ, min 3 replicas, PDB
    use_managed_services: bool     = True             # redis→ElastiCache/Azure Cache, postgres→RDS/Azure SQL etc.
    # NOTE: both approval gates below are now ALWAYS enforced structurally in
    # the graph (the proposer/extraction nodes route unconditionally into the
    # gate, which interrupts). These flags are retained for API compatibility
    # and only seed the proposer's initial `architecture_approved` value; they
    # no longer let a run skip a gate.
    require_architecture_approval: bool = False
    require_extraction_approval: bool = False
    # Observability/deploy guard. When False (default), the post-approval
    # observability stage does a PLAN-ONLY dry run — it never spends money or
    # creates real cloud resources. Flip to True to perform a real, guarded
    # `terraform apply` against the user's connected cloud account.
    enable_deploy: bool = False
    # Name of the GitHub-token secret (in the run owner's Key Vault) to use for
    # cloning + committing. Empty → the process-wide default GITHUB_TOKEN.
    # The operator picks one at pipeline config when several exist.
    github_token_ref: str = ""

# ── Phase 0 — typed slots for the "what else is deployable" work ─────────────
# These models carry signals the code_intelligence agent will start populating
# in Phase 2 (resolvers).  They are defined here so the schema is stable
# before any resolver writes to them; consumers (architecture_proposer,
# iac_generator) can read them right away, and absence of a signal is
# unambiguous (empty list / NONE enum / False).

class CodeReference(BaseModel):
    """A pointer to where in the source a signal was detected.  Used to give
    operators a reviewable audit trail for every inferred resource."""
    service_name: str
    file:         str
    line:         int = 0
    snippet:      str = ""


class CloudResourceRef(BaseModel):
    """A specific cloud resource the application references by name.

    Distinct from `ExternalService` (which is a category-level dependency
    like 'a postgres database').  This represents an *individual* resource
    such as a specific S3 bucket, SQS queue, or KMS key the app expects
    to exist — and from which the iac_generator must emit a matching
    Terraform resource plus the IAM grants implied by the call sites.
    """
    kind:             str                       # see _ALLOWED_RESOURCE_KINDS
    name:             str                       # logical name as the app uses it
    references:       list[CodeReference] = Field(default_factory=list)
    used_by_services: list[str]           = Field(default_factory=list)
    iam_actions:      list[str]           = Field(default_factory=list)
    properties:       dict[str, str]      = Field(default_factory=dict)


# Closed vocabulary for CloudResourceRef.kind.  Kept as a constant rather
# than a Literal so the cloud_sdk_resolver can extend it incrementally
# without breaking older serialised pipeline states.
_ALLOWED_RESOURCE_KINDS = frozenset({
    # ── AWS ──
    "s3_bucket", "sqs_queue", "sns_topic", "eventbridge_rule",
    "eventbridge_bus", "dynamodb_table", "ses_domain", "ses_identity",
    "secrets_manager_secret", "ssm_parameter", "kms_key",
    "ecr_repository",
    # AWS — extended (Amplify Gen 2, SAM, Serverless Framework targets,
    # ORM-resolved data tier, AI services).  These are needed by the
    # dependency_cloud_resolver and the declarative-IaC readers.
    "cognito_user_pool", "appsync_api", "lambda_function",
    "bedrock_model", "pinpoint_app", "rds_instance",
    "elasticache_cluster", "apigateway_rest_api", "apigateway_http_api",
    "cloudfront_distribution", "cloudwatch_log_group", "iam_role",
    # ── Azure ──
    "blob_container", "servicebus_queue", "servicebus_topic",
    "eventgrid_topic", "key_vault_secret", "cosmos_container",
    "acr_repository",
    # Azure — extended (Functions, Cosmos at account level, Cognitive
    # Services / OpenAI, Event Hubs, App Configuration, Managed Identity,
    # SQL DB, Redis, App Service, Storage Account).
    "function_app", "cosmos_account", "cognitive_services_account",
    "event_hub_namespace", "app_configuration", "managed_identity",
    "azure_sql_database", "azure_redis_cache", "app_service",
    "storage_account", "application_insights",
    # ── GCP ──
    "gcs_bucket", "pubsub_topic", "pubsub_subscription", "spanner_db",
    "secret_manager_secret", "firestore_collection", "gar_repository",
    # GCP — extended (Cloud Run, Cloud Functions, BigQuery, Vertex AI,
    # Cloud SQL, Firestore at DB level, Memorystore Redis).
    "cloud_run_service", "cloud_function", "bigquery_dataset",
    "vertex_ai_endpoint", "cloud_sql_instance", "firestore_database",
    "memorystore_redis",
    # ── Provider-agnostic / external SaaS ────────────────────────────
    # Used when the dependency itself doesn't reveal the cloud (e.g.
    # `prisma`, `mongoose`, `ioredis`) — provider is left "any" and
    # resolved later from env-var connection strings or wizard choice.
    # External SaaS providers (`provider="stripe"`, `"openai"`, etc.)
    # use these neutral kinds with the SaaS name in `provider`.
    "sql_database", "nosql_database", "kv_cache", "search_engine",
    "ai_model_endpoint", "payment_provider", "email_provider",
    "identity_provider", "cdn", "object_store",
})


class DomainRequirement(BaseModel):
    """A custom domain the application is configured to live on or call.

    Populated by the domain_resolver (Phase 2 / Track I) from CORS configs,
    OAuth redirect URIs, webhook target URLs, etc.  Drives ACM /
    KeyVault-cert + Route53 / DNS-zone + listener cert provisioning.
    """
    host:       str                                # api.example.com
    sources:    list[str] = Field(default_factory=list)
    needs_tls:  bool      = True


class ObservabilityBackend(BaseModel):
    """A telemetry / monitoring / error-tracking system the app talks to.

    `needs_collector` signals that the app emits OTLP and the cluster
    doesn't already have a collector — architecture_proposer should add
    one as a synthetic service.  `needs_sidecar` signals an APM agent
    (Datadog/New Relic) that requires a sidecar or daemonset injection.
    """
    kind:             str                          # otlp|prometheus|datadog|newrelic|sentry
    references:       list[CodeReference] = Field(default_factory=list)
    needs_collector:  bool = False
    needs_sidecar:    bool = False


class FeatureFlagBackend(BaseModel):
    """Feature-flag / experimentation SDK detected in the source."""
    provider:     str                              # launchdarkly|flagsmith|unleash|optimizely|configcat
    references:   list[CodeReference] = Field(default_factory=list)
    needs_relay:  bool = False                     # self-hosted relay/proxy needed


class AuthProvider(BaseModel):
    """An identity / authentication provider the application uses at runtime.

    `is_cloud_native` distinguishes managed services the platform can
    provision (Cognito, Azure AD B2C, Firebase Auth) from third-party
    SaaS (Auth0, Okta, Clerk, Supabase Auth) which require credential
    wiring but not infra emission.
    """
    provider:        str                              # cognito|auth0|okta|firebase|azure_ad|keycloak|clerk|supabase|workos
    references:      list[CodeReference] = Field(default_factory=list)
    is_cloud_native: bool = False


class WorkflowDefinition(BaseModel):
    """An orchestrator workflow file present in the repo (Step Functions,
    Logic Apps, Cloud Workflows, Airflow DAG, Prefect flow, Dagster job).
    These are first-class deployable artifacts, not container services."""
    kind:    str                                   # step_functions|logic_app|cloud_workflow|airflow_dag|prefect_flow|dagster_job
    name:    str
    file:    str
    states:  int = 0                               # complexity hint (number of states / tasks)


class DataPlatformIntegration(BaseModel):
    """Reference to an analytics / data-warehouse / lakehouse platform.

    `requires_provisioning` is True for things this pipeline can stand
    up itself (a dbt project in the repo, an Athena database to create);
    False for pre-existing externally-managed warehouses the app just
    queries.  Drives whether we emit IaC for it or just inject creds.
    """
    kind:                  str                     # bigquery|snowflake|redshift|databricks|dbt
    references:            list[CodeReference] = Field(default_factory=list)
    requires_provisioning: bool = False


class ComplianceSignals(BaseModel):
    """Signals that bend the deployment posture (encryption, audit logs,
    region pinning, multi-AZ) regardless of the user's HA flag."""
    pii_detected:     bool      = False
    pii_fields:       list[str] = Field(default_factory=list)
    hipaa_indicated:  bool      = False
    region_pins:      list[str] = Field(default_factory=list)


class ContainerImagePlan(BaseModel):
    """Where the image for a service should live on the target registry.

    Populated by the registry planner (Phase 2 / Track L) once the cloud
    provider is known.  iac_generator emits the matching registry/repo
    resources and wires pull-permissions / IRSA / Workload Identity.
    """
    service_name:        str
    registry:            str                       # ecr|acr|gar|ghcr|dockerhub
    repo_path:           str
    needs_iam_for_pull:  bool = True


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

    # Phase 4 outputs (cross-service edge discovery).
    # `services_edges` above covers direct A→B (HTTP/gRPC); these capture
    # the indirect pub/sub topology and findings the resolver couldn't
    # auto-route.  Used by the K8s/Terraform synthesizer to provision
    # topics, network policies, and to surface ambiguities to the operator.
    messaging_topology: list[MessagingTopic] = Field(default_factory=list)
    unresolved_edges:   list[UnresolvedEdge]         = Field(default_factory=list)
    # LLM-inferred annotations of Layer-1 residuals.  Populated ONLY by
    # code_intelligence's llm_enrichment step, never by deterministic
    # extraction — segregated + provenance-tagged so Layer 1 stays pure
    # and the frontend can surface them for USER validation.
    inferred_saas:      list[InferredExternalSaaS]   = Field(default_factory=list)
    review_env_var_suggestions: list[ReviewEnvVarSuggestion] = Field(default_factory=list)
    # Phase 6A — actual HTTP routes each service defines (not topology
    # guesses).  Source of truth for Ingress paths + probe endpoints.
    route_table: list[RouteInfo] = Field(default_factory=list)
    required_env_vars: list[str] = Field(default_factory=list)
    # Phase 5 — sensitivity classification of every detected env var.
    # Drives the K8s ConfigMap-vs-Secret split and the Terraform
    # Secret-Manager / Key-Vault entry list.  Each var appears in exactly
    # one bucket.  `review` = ambiguous; the synthesizer should default it
    # to Secret (fail safe) and flag it for operator confirmation.
    secret_env_vars: list[str] = Field(default_factory=list)
    config_env_vars: list[str] = Field(default_factory=list)
    review_env_vars: list[str] = Field(default_factory=list)
    exposed_ports: list[int] = Field(default_factory=list)
    external_services: list[ExternalService] = Field(default_factory=list)
    # Operator choice (extraction gate) per data dependency name:
    #   "managed"  → the pipeline provisions a managed cloud DB for it
    #   "external" → it stays an EXTERNAL dependency (wire credentials only,
    #                do NOT provision). Absent ⇒ default (managed).
    data_service_modes: dict[str, str] = Field(default_factory=dict)
    # For EXTERNAL data dependencies, the operator's connection string is stored
    # in the run owner's Key Vault; this maps the app env var it fills (e.g.
    # MONGO_URI) → the vault secret NAME. Only the reference lives here (safe to
    # checkpoint); the deploy stage resolves it from the vault. The secret VALUE
    # never touches the report/state. See backend/api/services/vcs_credentials.py.
    external_secret_refs: dict[str, str] = Field(default_factory=dict)
    entry_point: str = ""
    start_command: str = ""
    build_command: str = ""
    build_output_dir: str = ""
    # Health check (k8s)
    health_endpoint: Optional[str] = None
    health_port: int = 0 # 0 = same as first exposed port
    # Existing IaC hints
    has_dockerfile: bool = False
    has_compose: bool = False
    has_helm_chart: bool = False
    has_terraform: bool = False
    # `has_existing_iac` is broader than `has_terraform` — covers any
    # operations-level IaC system (CDK, CDKTF, Pulumi, Bicep, ARM,
    # standalone CloudFormation) whose presence means the repo manages
    # its own infrastructure pipeline.  Set by `existing_iac_detector`
    # (Module B gate) and used by the iac_generator to skip generation
    # rather than compete with the user's existing state.
    has_existing_iac: bool      = False
    existing_iac_paths: list[str] = Field(default_factory=list)
    existing_iac_systems: list[str] = Field(default_factory=list)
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
    image_pull_policy: str = "IfNotPresent"  # IfNotPresent, Always, Never

    # API Gateway / Ingress configuration.  Only `api_gateway_type` is
    # consumed downstream (artifact_generator sets the K8s
    # ingressClassName from it).  The host comes from
    # `domain_requirements` and the ingress is emitted from
    # `ingress_routes` presence — so no enabled/domain fields here.
    api_gateway_type: str = ""  # "nginx", "istio", "kong", "aws-alb"

    # Auto-scaling configuration
    enable_hpa: bool = False  # Horizontal Pod Autoscaling
    hpa_target_cpu_percent: int = 80
    hpa_target_memory_percent: int = 70
    hpa_min_replicas: int = 1
    hpa_max_replicas: int = 10

    # Kubernetes manifests bundled with the repo (populated by code_intelligence
    # when has_kubernetes_manifests=True so the iac_generator can use them
    # verbatim instead of synthesising new ones).
    has_kubernetes_manifests: bool = False
    kubernetes_manifests: dict[str, str] = Field(default_factory=dict)

    # Kompose-generated K8s manifests (populated when docker-compose.yml exists
    # and no Helm/K8s manifests are already present — a structural skeleton,
    # not deployable as-is; iac_generator must layer policy on top).
    kompose_manifests: dict[str, str] = Field(default_factory=dict)
    # Names of services whose kompose manifests still contain placeholder values
    # we seeded to make kompose parse (e.g. unset ${VAR} → 'placeholder' or
    # '8080').  These need operator input or registry lookup before deployment.
    kompose_unresolved: list[str] = Field(default_factory=list)
    # Source-of-truth indicator for downstream agents:
    #   "existing_k8s"  → use kubernetes_manifests directly
    #   "kompose"       → use kompose_manifests with hardening overlay
    #   "synthesise"    → no manifests; generate from architecture_report
    manifest_source: str = "synthesise"

    # ── Phase 0 — extended signal slots ─────────────────────────────────────
    # Populated by the Phase 2 resolvers (cloud SDK grep, frontend shape,
    # workload kind, observability, integrations, workflows, data platform,
    # domain, compliance, registry).  All defaults are safe-empty so the
    # absence of a signal is unambiguous and existing pipelines that don't
    # yet populate these keep working unchanged.
    required_cloud_resources: list[CloudResourceRef]      = Field(default_factory=list)
    domain_requirements:      list[DomainRequirement]     = Field(default_factory=list)
    secrets_backend:          SecretsBackend              = SecretsBackend.NONE
    observability_backends:   list[ObservabilityBackend]  = Field(default_factory=list)
    feature_flag_backends:    list[FeatureFlagBackend]    = Field(default_factory=list)
    auth_providers:           list[AuthProvider]          = Field(default_factory=list)
    workflows:                list[WorkflowDefinition]    = Field(default_factory=list)
    data_integrations:        list[DataPlatformIntegration] = Field(default_factory=list)
    compliance_signals:       ComplianceSignals           = Field(default_factory=ComplianceSignals)
    container_image_plans:    list[ContainerImagePlan]    = Field(default_factory=list)

    def to_prompt_str(self) -> str:
        """Compact markdown representation for LLM prompts.

        Includes only populated, IaC-relevant fields. Omits empty collections,
        default-value-only objects, and internal-only fields (kompose_manifests,
        raw dependencies, etc.).
        """
        lines: list[str] = []

        # ── Overview ──────────────────────────────────────────────────────────
        lines.append("## Architecture Overview")
        lines.append(f"- Type: {getattr(self.architecture_type, 'value', self.architecture_type)}")
        if self.primary_language:
            lines.append(f"- Primary language: {self.primary_language}")
        if self.languages:
            lines.append(f"- Languages: {', '.join(self.languages)}")
        flags = []
        if self.has_dockerfile:   flags.append("Dockerfile")
        if self.has_compose:      flags.append("docker-compose")
        if self.has_helm_chart:   flags.append("Helm")
        if self.has_terraform:    flags.append("Terraform")
        if flags:
            lines.append(f"- Existing IaC: {', '.join(flags)}")
        if self.ci_cd_platform:
            lines.append(f"- CI/CD: {self.ci_cd_platform}")
        if self.container_registry:
            lines.append(f"- Container registry: {self.container_registry}")
        if self.api_gateway_type:
            lines.append(f"- API gateway: {self.api_gateway_type}")

        # ── Services ──────────────────────────────────────────────────────────
        if self.services:
            lines.append(f"\n## Services ({len(self.services)})")
            # Build workload profile lookup
            wp = {p.service_name: p for p in (self.services_workload_profiles or [])}
            header = "| service | language | framework | ports | replicas | cpu | memory |"
            sep    = "|---------|----------|-----------|-------|----------|-----|--------|"
            lines += [header, sep]
            for svc in self.services:
                p = wp.get(svc.name)
                replicas = p.recommended_replicas if p else 1
                cpu      = p.recommended_cpu      if p else "0.25"
                mem      = p.recommended_memory   if p else "256Mi"
                ports    = ", ".join(str(x) for x in svc.exposed_ports) if svc.exposed_ports else "-"
                fw       = svc.framework or "-"
                lines.append(
                    f"| {svc.name} | {svc.language or '?'} | {fw} "
                    f"| {ports} | {replicas} | {cpu} | {mem} |"
                )

        # ── External services ─────────────────────────────────────────────────
        # Split by the operator's managed/external choice: "external"
        # dependencies must NOT be provisioned — only their credentials wired.
        if self.external_services:
            modes = self.data_service_modes or {}
            provision = [e for e in self.external_services
                         if modes.get(e.name, "managed") != "external"]
            external = [e for e in self.external_services
                        if modes.get(e.name, "managed") == "external"]
            if provision:
                lines.append("\n## External Services (provision as managed resources)")
                lines.append("| name | type |")
                lines.append("|------|------|")
                for ext in provision:
                    lines.append(f"| {ext.name} | {getattr(ext.type, 'value', ext.type)} |")
            if external:
                lines.append("\n## External Dependencies (DO NOT provision — wire credentials only)")
                lines.append("| name | type |")
                lines.append("|------|------|")
                for ext in external:
                    lines.append(f"| {ext.name} | {getattr(ext.type, 'value', ext.type)} |")

        # ── Service dependencies ───────────────────────────────────────────────
        if self.services_edges:
            lines.append("\n## Service Dependencies")
            for e in self.services_edges:
                critical = " *(critical)*" if e.is_critical else ""
                lines.append(
                    f"- {e.service_from} → {e.service_to}"
                    f" [{e.protocol}, {e.communication_pattern}]{critical}"
                )

        # ── Storage ───────────────────────────────────────────────────────────
        if self.storage_specs:
            lines.append("\n## Storage Requirements")
            lines.append("| service | mount_path | size | access_mode |")
            lines.append("|---------|------------|------|-------------|")
            for s in self.storage_specs:
                lines.append(f"| {s.service_name} | {s.mount_path} | {s.size} | {s.access_mode} |")

        # ── Ingress ───────────────────────────────────────────────────────────
        if self.ingress_routes:
            lines.append("\n## Ingress Routes")
            lines.append("| path | service | port | protocols |")
            lines.append("|------|---------|------|-----------|")
            for r in self.ingress_routes:
                lines.append(
                    f"| {r.path} | {r.service_name} | {r.service_port}"
                    f" | {', '.join(r.protocols)} |"
                )

        # ── Config / env vars ─────────────────────────────────────────────────
        if self.config_specs:
            lines.append("\n## Service Configuration (env vars / mounted files)")
            for cs in self.config_specs:
                ev_count = len(cs.env_vars)
                mf_count = len(cs.keys)
                parts = []
                if ev_count: parts.append(f"{ev_count} env vars")
                if mf_count: parts.append(f"{mf_count} mounted files")
                if parts:
                    lines.append(f"- {cs.name}: {', '.join(parts)}")

        if self.required_env_vars:
            lines.append(f"\n**Required env vars:** {', '.join(self.required_env_vars[:20])}"
                         + (" …" if len(self.required_env_vars) > 20 else ""))

        # ── HPA ───────────────────────────────────────────────────────────────
        if self.enable_hpa:
            lines.append(
                f"\n## Auto-scaling (HPA)\n"
                f"- Target CPU: {self.hpa_target_cpu_percent}%,"
                f" Memory: {self.hpa_target_memory_percent}%\n"
                f"- Replicas: {self.hpa_min_replicas}–{self.hpa_max_replicas}"
            )

        return "\n".join(lines)

class ComputePlatform(str, Enum):
    """Top-level deployment platform — anchors every other IaC decision."""
    # Kubernetes managed services
    EKS = "eks"
    AKS = "aks"
    GKE = "gke"
    # Serverless containers
    ECS_FARGATE     = "ecs_fargate"
    AZURE_CONTAINER_APPS = "azure_container_apps"
    CLOUD_RUN       = "cloud_run"
    # FaaS
    LAMBDA          = "lambda"
    AZURE_FUNCTIONS = "azure_functions"
    GCP_FUNCTIONS   = "gcp_functions"
    # PaaS / VM (fallback)
    APP_SERVICE     = "app_service"
    VM              = "vm"


class DataServiceDecision(BaseModel):
    """One concrete data dependency the deployment will provision.

    Anchored by `name` — must echo an ExternalService.name from the
    ArchitectureReport so the IaC agent knows which dependency this
    decision covers."""
    name:     str                       # echoes ExternalService.name
    kind:     str = "managed"           # managed | serverless | self_hosted
    engine:   str = ""                  # postgres | mysql | redis | mongodb | ...
    sku:      str = ""                  # db.t3.micro | B_Standard_B1ms | db-f1-micro | ...
    ha:       bool = False              # multi-AZ / zone-redundant
    notes:    str = ""


class DeploymentArchitecture(BaseModel):
    """Frozen set of deployment decisions — the IaC generator's contract.

    Produced by the architecture_proposer agent and (optionally) reviewed
    by the user before IaC synthesis. Pinning these upstream turns the
    IaC step from inference-heavy authoring into mechanical translation,
    which is where the recipe-composition path becomes the default.
    """
    cloud:              CloudProvider
    # The DEFAULT compute platform for any service whose ServiceKind doesn't
    # mandate a different shape (i.e. plain ServiceKind.SERVICE).  Per-kind
    # overrides land in `service_platforms` below.
    compute_platform:   ComputePlatform
    networking:         str = "new_vpc"          # new_vpc | existing_vpc | none
    cidr_block:         str = "10.0.0.0/16"      # when networking == new_vpc
    multi_az:           bool = False
    ingress:            str = ""                 # alb | nginx | app_gateway | cloud_lb | api_gateway | none
    data_services:      list[DataServiceDecision] = Field(default_factory=list)
    observability:      str = ""                 # cloudwatch | azure_monitor | gcp_ops | none
    # Optional pointer at a curated recipe in
    # backend/orchestrator/agents/iac_generator/recipes/. When set, the
    # IaC generator tries the recipe BEFORE asking the LLM to author HCL.
    recipe_hint:        str = ""
    rationale:          str = ""                 # short LLM-authored justification

    # ── Phase 3 decisions derived from Phase-2 signals ──────────────────────
    # `service_platforms` is keyed by ServiceInfo.name; values are platform
    # slugs such as "s3_cloudfront", "lambda", "lambda_cron",
    # "azure_container_app_job", "sagemaker_endpoint".  Services absent from
    # this dict deploy with `compute_platform`.  Services with the special
    # value "EXCLUDE" (mobile/desktop clients) are skipped entirely by the
    # iac_generator.
    service_platforms:       dict[str, str] = Field(default_factory=dict)
    # Networking-shape decisions driven by runtime signals.
    needs_nat_gateway:       bool = False
    needs_sticky_sessions:   bool = False
    # Observability infra to materialise alongside the user's services.
    needs_otlp_collector:    bool = False
    needs_apm_sidecars:      list[str] = Field(default_factory=list)   # ["datadog","newrelic"]
    needs_flag_relays:       list[str] = Field(default_factory=list)   # ["unleash","flagsmith"]
    # Compliance-driven overrides — these tighten the baseline regardless of
    # the user's HA / cost preferences.
    enforce_kms_everywhere:  bool = False
    enforce_multi_az:        bool = False
    pinned_region:           str = ""

    def to_prompt_str(self) -> str:
        """Compact representation for downstream prompts."""
        multi_az = self.multi_az or self.enforce_multi_az
        lines = [
            "## Locked Deployment Architecture",
            f"- Cloud: {getattr(self.cloud, 'value', self.cloud)}",
            f"- Default compute (for plain service-kind units): "
            f"{getattr(self.compute_platform, 'value', self.compute_platform)}",
            f"- Networking: {self.networking}"
            + (f" ({self.cidr_block})" if self.networking == 'new_vpc' else ""),
            f"- Multi-AZ: {multi_az}"
            + (" (enforced by compliance)" if self.enforce_multi_az and not self.multi_az else ""),
        ]
        # Each `needs_*` flag becomes its own MUST-emit line.  Bullet points
        # alone get treated as suggestions by the LLM — explicit imperatives
        # are what actually land in the generated Terraform.
        if self.needs_nat_gateway:
            lines.append(
                "- **MUST emit a NAT gateway** (`aws_nat_gateway` + `aws_eip` "
                "on AWS, `azurerm_nat_gateway` on Azure, `google_compute_router_nat` "
                "on GCP) — at least one private-subnet service needs outbound internet "
                "access for external dependencies / managed-service control planes."
            )
        if self.pinned_region:
            lines.append(
                f"- **MUST pin region** to `{self.pinned_region}` on every "
                "regional resource (data-residency requirement)."
            )
        if self.enforce_kms_everywhere:
            lines.append(
                "- **MUST enable KMS / customer-managed encryption** on every "
                "storage resource (S3 / RDS / EBS / Blob / Cosmos / GCS / "
                "Cloud SQL).  PII / HIPAA signal present."
            )
        if self.ingress:
            ingress_line = f"- Ingress: {self.ingress}"
            if self.needs_sticky_sessions:
                ingress_line += (
                    " — **MUST configure session stickiness** "
                    "(ALB target-group `stickiness { type='lb_cookie' }`, "
                    "App Gateway cookie-based affinity, or Cloud LB session "
                    "affinity) because at least one service holds long-lived "
                    "WebSocket / SSE / gRPC-streaming connections."
                )
            lines.append(ingress_line)
        if self.observability:
            lines.append(f"- Observability: {self.observability}")
        if self.needs_otlp_collector:
            lines.append(
                "- **MUST deploy an OTLP collector** (e.g. "
                "`otel/opentelemetry-collector-contrib`) as a synthetic service "
                "alongside the application services — at least one service is "
                "configured to send OTLP traces/metrics but no collector "
                "endpoint is provided externally."
            )
        if self.needs_apm_sidecars:
            lines.append(
                "- **MUST attach APM sidecars** ("
                + ", ".join(self.needs_apm_sidecars)
                + ") to every service that references those agents — Datadog/"
                "New Relic require an in-pod / per-task agent process to "
                "collect traces."
            )
        if self.needs_flag_relays:
            lines.append(
                "- **MUST deploy feature-flag relay(s)** ("
                + ", ".join(self.needs_flag_relays)
                + ") — these SDKs are configured for self-hosted relays rather "
                "than the SaaS edge."
            )
        if self.service_platforms:
            non_excluded = [
                (n, p) for n, p in sorted(self.service_platforms.items())
                if p != "EXCLUDE"
            ]
            excluded = [n for n, p in sorted(self.service_platforms.items())
                        if p == "EXCLUDE"]
            lines.append("- Per-service compute platforms:")
            for svc_name, platform in non_excluded:
                lines.append(f"  * {svc_name} → {platform}")
            for svc_name in excluded:
                lines.append(
                    f"  * {svc_name} → EXCLUDED from infra (mobile/desktop client)"
                )
            # Make exclusivity LOUD — the LLM has previously kept emitting
            # ECS/EKS/AKS/GKE task definitions for services that should be
            # deployed exclusively via S3+CloudFront / Lambda / SageMaker.
            if non_excluded:
                lines.append("")
                lines.append(
                    "**CRITICAL EXCLUSIVITY RULE:** Each service listed under "
                    "'Per-service compute platforms' MUST be deployed using "
                    "ONLY the indicated platform.  Do NOT also emit container "
                    "resources (ECS task definition, ECS service, EKS/AKS/GKE "
                    "Deployment, Cloud Run service, Container App) for that "
                    "service — even if the architecture report lists it with "
                    "an exposed port.  The default compute platform is the "
                    "fallback for services NOT in this list."
                )
            if excluded:
                lines.append(
                    "**EXCLUDED services emit NO Terraform resources at all** "
                    "(mobile/desktop clients have no cloud footprint)."
                )
        if self.data_services:
            lines.append("- Data services:")
            for d in self.data_services:
                bits = [d.kind, d.engine, d.sku]
                bits = [b for b in bits if b]
                lines.append(f"  * {d.name} → {' / '.join(bits)}" + (" (HA)" if d.ha else ""))
        if self.rationale:
            lines.append(f"\n_Rationale:_ {self.rationale}")
        return "\n".join(lines)


class IaCOutput(BaseModel):
    """Output of IaC Generator Agent"""
    # Per-service Dockerfiles {service_name: content} — a polyglot repo
    # has one image per service, so a single Dockerfile can't represent
    # it.  `dockerfile` is kept as the primary service's content for
    # back-compat with single-image consumers.
    dockerfiles: dict[str, str] = Field(default_factory=dict)
    dockerfile: str = ""
    k8s_manifests: dict[str, str] = Field(default_factory=dict)
    helm_chart: dict[str, str] = Field(default_factory=dict)
    # Terraform delivered as a real multi-file project
    # {filename: content} — versions.tf, provider.tf, variables.tf,
    # main.tf, terraform.tfvars.example.  `terraform_script` is kept as
    # the complete self-contained concatenation for single-file consumers.
    terraform_files: dict[str, str] = Field(default_factory=dict)
    terraform_script: str = ""
    validation_passed: bool = False
    # Deepest validation layer the Terraform actually cleared:
    # "validate" (HCL + schema only) or "plan" (a real terraform plan ran).
    validation_layer: str = ""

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
    # Per-scanner soft failures collected while building this report.
    # Populated when a scanner ran but didn't complete cleanly — e.g.
    # trivy's vuln DB download timed out, semgrep failed to load a
    # ruleset, sandbox script crashed.  The findings list is still
    # surfaced as-is; consumers should render a banner like "Trivy didn't
    # complete cleanly — findings shown may be incomplete" when this list
    # is non-empty, so the user doesn't read "0 findings" as "clean repo."
    scanner_warnings: list[str] = Field(default_factory=list)

class CloudSelection(BaseModel):
    """Output of Cloud Selector Agent"""
    recommended: CloudProvider = CloudProvider.AZURE
    scores: dict[str, str] = Field(default_factory=dict)
    justification: str = ""


class DeploymentEvent(BaseModel):
    """One timestamped step in the observability/deploy stage — the audit trail
    the wizard renders as a timeline (apply started/failed, health, rollback)."""
    ts: str
    kind: str          # apply_started | apply_succeeded | apply_failed |
                       # health_ok | health_failed | remediation |
                       # rolled_back | live | dry_run | aborted
    detail: str = ""


class DeploymentReport(BaseModel):
    """Output of the Observability Agent (post-approval deploy stage).

    v1 is INFRA-ONLY: it applies the generated Terraform (cluster + DB +
    networking) against the user's cloud and reports the outcome. It does NOT
    yet deploy the application workloads or expose a public URL — so
    `health_passed`/`LIVE` mean "infrastructure provisioned", not "app
    reachable". See docs/observability-agent-design.md.
    """
    status: DeploymentStatus = DeploymentStatus.PENDING   # DEPLOYING/LIVE/ROLLED_BACK/FAILED
    cloud: str = ""                                        # aws|azure|gcp
    applied: bool = False                                  # a real apply ran (vs dry-run)
    dry_run: bool = False                                  # plan-only (enable_deploy was off)
    resources_created: int = 0
    outputs: dict[str, Any] = Field(default_factory=dict)  # terraform outputs (non-sensitive)
    endpoints: list[str] = Field(default_factory=list)     # reachable URLs (empty in v1)
    health_passed: bool = False                            # infra provisioned (v1 meaning)
    remediations: list[str] = Field(default_factory=list)  # actions taken (e.g. "destroy")
    events: list[DeploymentEvent] = Field(default_factory=list)
    error: Optional[str] = None
    state_backend_ref: str = ""                            # where tfstate lives (for later destroy)
    duration_seconds: float = 0.0
    # ── App reachability (phases B–D: build images → deploy workloads → expose)
    app_deployed: bool = False                            # workloads applied to the cluster
    app_reachable: bool = False                           # the app answered an HTTP probe
    app_url: str = ""                                     # public URL once exposed (empty until then)
    images_pushed: list[str] = Field(default_factory=list)  # images built+pushed to the registry
    app_deploy_error: Optional[str] = None                # why app-deploy didn't fully succeed
    # Live health snapshot captured at deploy time (pods/nodes/alerts/warnings);
    # the same shape the live-health endpoint returns. See observability/monitor.py.
    health_snapshot: dict[str, Any] = Field(default_factory=dict)

class PipelineState(BaseModel):
    """The state carried through every langggraph node"""
    #-----------Identity-----------
    run_id: str
    user_id: str
    # Organisation that owns this run — scopes which custom OPA policies the
    # iac_security agent loads/evaluates. Empty when the run isn't org-scoped.
    org_id: str = ""
    repo_url: str
    config: PipelineConfig = Field(default_factory=PipelineConfig)
    status: DeploymentStatus = DeploymentStatus.PENDING
    #-----------Agent outputs-----------
    architecture_report: Optional[ArchitectureReport] = None
    source_security_report: Optional[AuditReport] = None
    iac_output: Optional[IaCOutput] = None
    audit_report: Optional[AuditReport] = None
    cloud_selection: Optional[CloudSelection] = None
    proposed_architecture: Optional[DeploymentArchitecture] = None
    # Output of the observability/deploy stage (post-approval). Carries the
    # terraform-apply outcome, outputs, health, and any rollback. None until
    # the observability node runs.
    deployment_report: Optional["DeploymentReport"] = None
    # User chose to override a FAILED source-security compliance check at the
    # security-review gate (continue despite unfixable HIGH/CRITICAL findings).
    security_override: bool = False
    # User validated the extracted facts (code_intelligence) at the
    # extraction-review gate.
    extraction_approved: bool = False
    architecture_approved: bool = False
    # Pre-deployment Infracost estimate of the generated Terraform
    # (populated by the FinOps agent from `iac_output.terraform_files`).
    # Surfaced at the human-approval gate so the developer can make an
    # informed deploy decision.
    iac_cost_estimate: Optional["IaCCostEstimate"] = None
    # Post-deployment cost reports for the user's connected cloud accounts
    # (best-effort context; empty when no accounts / not yet deployed).
    # Serialised FinOpsReport dicts.
    finops_reports: list[dict[str, Any]] = Field(default_factory=list)
    #-----------GitOps-----------
    pr_approved: bool = False
    #-----------Traceability-----------
    error: Optional[str] = None
    #-----------IaC generation retry tracking-----------
    iac_generation_attempts: int = 0
    iac_max_attempts: int = 3
    iac_exhausted: bool = False
    # SEPARATE counter for the iac_security_scan → iac_generator regeneration
    # loop. Must NOT reuse iac_generation_attempts: the generator RESETS that to
    # 0 each run (recipe-first path), which made the security loop unbounded
    # (deterministic IaC → same findings → retry forever). Incremented by the
    # security agent each pass; capped here.
    iac_security_retries: int = 0
    iac_max_security_retries: int = 2
    #-----------Sandbox lifecycle-----------
    # NOTE: the live sandbox handle (GitHubAdapter) is NOT stored here — it
    # isn't serialisable and would break the checkpointer. It lives in
    # backend.shared.sandbox_registry, keyed by run_id. Only this flag is
    # carried in state.
    sandbox_created: bool = False
    class Config:
        use_enum_values = True

    @model_validator(mode="after")
    def _seed_cloud_selection_from_preference(self) -> "PipelineState":
        """When the user pinned a cloud in the wizard (`config.preferred_
        cloud`) but `cloud_selection` isn't set yet, seed it from the
        preference.  This holds the invariant "preferred_cloud set ⇒
        cloud_selection populated" for EVERY entry point, so the pipeline
        can skip the cloud_selector node entirely when a preference exists
        (it has nothing to add) without tripping the downstream
        `architecture_proposer` precondition that requires cloud_selection.

        Only seeds when `cloud_selection is None`, so an inferred selection
        (the no-preference path, set by the cloud_selector) is never
        clobbered on subsequent state reconstructions.
        """
        if self.cloud_selection is None and self.config is not None:
            preferred = getattr(self.config, "preferred_cloud", None)
            if preferred is not None:
                self.cloud_selection = CloudSelection(
                    recommended=preferred,
                    justification=(
                        f"User-selected provider from pipeline config: "
                        f"{getattr(preferred, 'value', preferred)}"
                    ),
                )
        return self