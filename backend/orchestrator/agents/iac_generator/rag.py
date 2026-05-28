import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
from backend.shared.schemas.pipeline_state import ArchitectureReport, CloudSelection

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).parent.parent.parent.parent.parent
VECTOR_DB_PATH = str(_PROJECT_ROOT / "scripts" / "vector_db")
COLLECTION_NAME = "iac_knowledge_base"
EMBEDDING_MODEL = "sentence-transformers/all-mpnet-base-v2"

# Cap the RAG section so the prompt stays focused and within budget.
# `must_keep` entries (per-service stacks + required compute stack + per-kind
# resource lifecycle) are NOT capped — only the similarity-extras layer is.
# `_EXTRAS_BUDGET` lets mixed-workload deployments (which can produce 30+
# must-keep entries across multiple platforms) still get a few similarity
# hits without the prompt ballooning.
_MAX_RAG_RESOURCES = 8           # similarity-extras cap (legacy name kept for tests)
_EXTRAS_BUDGET     = 6           # max extras when must_keep is already large
_MAX_EXAMPLES_PER_RESOURCE = 1

# Resources that don't apply when the locked compute platform is
# serverless / managed.  Without this filter, RAG surfaces e.g.
# `aws_autoscaling_group` for an ECS-Fargate deployment, and the LLM
# happily wires it in — burning attempts on a resource that has no
# business being there.  Match is by resource-name prefix.
_PLATFORM_EXCLUDE_PREFIXES: dict[str, tuple[str, ...]] = {
    "ecs_fargate":          ("aws_autoscaling_", "aws_launch_template",
                             "aws_launch_configuration", "aws_instance",
                             "aws_ec2_"),
    "lambda":               ("aws_autoscaling_", "aws_launch_template",
                             "aws_launch_configuration", "aws_instance",
                             "aws_ec2_", "aws_ecs_", "aws_eks_"),
    "cloud_run":            ("google_compute_instance",
                             "google_compute_instance_group",
                             "google_compute_autoscaler"),
    "gcp_functions":        ("google_compute_instance",
                             "google_compute_instance_group",
                             "google_compute_autoscaler",
                             "google_container_"),
    "azure_container_apps": ("azurerm_virtual_machine",
                             "azurerm_linux_virtual_machine",
                             "azurerm_windows_virtual_machine",
                             "azurerm_virtual_machine_scale_set",
                             "azurerm_kubernetes_"),
    "azure_functions":      ("azurerm_virtual_machine",
                             "azurerm_linux_virtual_machine",
                             "azurerm_windows_virtual_machine",
                             "azurerm_virtual_machine_scale_set",
                             "azurerm_kubernetes_"),
}


def _is_platform_compatible(resource_name: str, compute_platform: str) -> bool:
    prefixes = _PLATFORM_EXCLUDE_PREFIXES.get(compute_platform or "", ())
    return not any(resource_name.startswith(p) for p in prefixes)


# ── External-service → KB-aligned synonym ─────────────────────────────────────
# The KB indexes managed services under their TERRAFORM-RESOURCE name
# (`documentdb`, `elasticache`, `cosmosdb`…), not under the engine name the
# repo analyzer detects (`mongodb`, `redis`…). Without translation, the KB
# entry for the actual managed equivalent never surfaces and the LLM has
# to hallucinate the resource.  Keys are lowercased; lookup tries subtype
# first, then name, then service-type.
_MANAGED_SERVICE_SYNONYMS: dict[tuple[str, str], str] = {
    # ── aws ───────────────────────────────────────────────────────────
    ("aws",     "mongodb"):       "documentdb docdb cluster instance",
    ("aws",     "redis"):         "elasticache redis replication group",
    ("aws",     "memcached"):     "elasticache memcached cluster",
    ("aws",     "postgres"):      "rds db_instance postgres",
    ("aws",     "postgresql"):    "rds db_instance postgres",
    ("aws",     "mysql"):         "rds db_instance mysql",
    ("aws",     "mariadb"):       "rds db_instance mariadb",
    ("aws",     "kafka"):         "msk cluster kafka",
    ("aws",     "rabbitmq"):      "mq broker rabbitmq",
    ("aws",     "elasticsearch"): "opensearch elasticsearch domain",
    ("aws",     "opensearch"):    "opensearch domain",
    # ── azurerm ───────────────────────────────────────────────────────
    ("azurerm", "mongodb"):       "cosmosdb mongo account",
    ("azurerm", "redis"):         "redis_cache",
    ("azurerm", "postgres"):      "postgresql_flexible_server",
    ("azurerm", "postgresql"):    "postgresql_flexible_server",
    ("azurerm", "mysql"):         "mysql_flexible_server",
    ("azurerm", "mariadb"):       "mariadb_server",
    ("azurerm", "kafka"):         "eventhub namespace",
    ("azurerm", "elasticsearch"): "search_service",
    # ── google ────────────────────────────────────────────────────────
    ("google",  "redis"):         "memorystore redis instance",
    ("google",  "postgres"):      "sql_database_instance postgres",
    ("google",  "postgresql"):    "sql_database_instance postgres",
    ("google",  "mysql"):         "sql_database_instance mysql",
    ("google",  "kafka"):         "pubsub topic subscription",
}


def _managed_synonym(provider: str, ext_svc) -> str | None:
    """Resolve a KB-aligned synonym for an ExternalService, trying the most
    specific identifier first (subtype → name → type)."""
    candidates = [
        getattr(ext_svc, "subtype", "") or "",
        getattr(ext_svc, "name", "") or "",
        getattr(getattr(ext_svc, "type", None), "value", "") or "",
    ]
    for c in candidates:
        c = c.strip().lower()
        if not c:
            continue
        syn = _MANAGED_SERVICE_SYNONYMS.get((provider, c))
        if syn:
            return syn
    return None


# ── KB noise denylist ─────────────────────────────────────────────────────────
# Resources that consistently surface for unrelated similarity queries and
# crowd out the real boilerplate (e.g. `aws_ecs_express_gateway_service`
# is not a real hashicorp/aws resource; `aws_default_*` are default-VPC
# helpers we never use because we always create a new VPC).
_KB_DENYLIST: set[str] = {
    "aws_ecs_express_gateway_service",
    "aws_default_subnet",
    "aws_default_vpc",
    "aws_default_security_group",
    "aws_default_route_table",
    "aws_default_network_acl",
}


# ── Required deterministic stack per (provider, engine/type) ────────────────
# For managed databases / caches / queues, similarity search routinely drifts
# off the canonical resource (e.g. `mongodb` query retrieves
# `aws_docdb_cluster_instance` and `aws_docdbelastic_cluster` but misses the
# base `aws_docdb_cluster`).  This map pulls the full canonical set by exact
# name — no embedding involved.  Keys are lowercased and matched against
# `ExternalService.subtype` first, then `.name`, then `.type.value`.
_MANAGED_SERVICE_STACK: dict[tuple[str, str], tuple[str, ...]] = {
    # ── aws ────────────────────────────────────────────────────────
    ("aws", "mongodb"):    ("aws_docdb_cluster", "aws_docdb_cluster_instance",
                            "aws_docdb_subnet_group"),
    ("aws", "redis"):      ("aws_elasticache_replication_group",
                            "aws_elasticache_subnet_group"),
    ("aws", "memcached"):  ("aws_elasticache_cluster",
                            "aws_elasticache_subnet_group"),
    ("aws", "postgres"):   ("aws_db_instance", "aws_db_subnet_group",
                            "aws_db_parameter_group"),
    ("aws", "postgresql"): ("aws_db_instance", "aws_db_subnet_group",
                            "aws_db_parameter_group"),
    ("aws", "mysql"):      ("aws_db_instance", "aws_db_subnet_group",
                            "aws_db_parameter_group"),
    ("aws", "mariadb"):    ("aws_db_instance", "aws_db_subnet_group",
                            "aws_db_parameter_group"),
    ("aws", "kafka"):      ("aws_msk_cluster", "aws_msk_configuration"),
    ("aws", "rabbitmq"):   ("aws_mq_broker",),
    ("aws", "elasticsearch"): ("aws_opensearch_domain",),
    ("aws", "opensearch"): ("aws_opensearch_domain",),
    # ── azurerm ────────────────────────────────────────────────────
    ("azurerm", "mongodb"):    ("azurerm_cosmosdb_account",),
    ("azurerm", "redis"):      ("azurerm_redis_cache",),
    ("azurerm", "postgres"):   ("azurerm_postgresql_flexible_server",
                                "azurerm_postgresql_flexible_server_database"),
    ("azurerm", "postgresql"): ("azurerm_postgresql_flexible_server",
                                "azurerm_postgresql_flexible_server_database"),
    ("azurerm", "mysql"):      ("azurerm_mysql_flexible_server",
                                "azurerm_mysql_flexible_database"),
    ("azurerm", "kafka"):      ("azurerm_eventhub_namespace", "azurerm_eventhub"),
    ("azurerm", "elasticsearch"): ("azurerm_search_service",),
    # ── google ─────────────────────────────────────────────────────
    ("google", "redis"):       ("google_redis_instance",),
    ("google", "postgres"):    ("google_sql_database_instance", "google_sql_database"),
    ("google", "postgresql"):  ("google_sql_database_instance", "google_sql_database"),
    ("google", "mysql"):       ("google_sql_database_instance", "google_sql_database"),
    ("google", "kafka"):       ("google_pubsub_topic", "google_pubsub_subscription"),
}


def _managed_stack(provider: str, ext_svc) -> tuple[str, ...] | None:
    """Resolve the exact-name resource stack for a managed external service.
    Tries subtype → name → service-type, same priority as `_managed_synonym`."""
    candidates = [
        getattr(ext_svc, "subtype", "") or "",
        getattr(ext_svc, "name", "") or "",
        getattr(getattr(ext_svc, "type", None), "value", "") or "",
    ]
    for c in candidates:
        c = c.strip().lower()
        if not c:
            continue
        stack = _MANAGED_SERVICE_STACK.get((provider, c))
        if stack:
            return stack
    return None


# ── Required deterministic stack per (provider, compute_platform) ────────────
# Pulled by EXACT NAME (not similarity) because these are the stable
# boilerplate resources every deployment on this platform needs, and
# similarity search alone is too noisy to surface them reliably.
_REQUIRED_STACK: dict[tuple[str, str], tuple[str, ...]] = {
    # ── AWS — long-running container workloads ──────────────────────────
    ("aws", "ecs_fargate"): (
        "aws_ecs_cluster", "aws_ecs_task_definition", "aws_ecs_service",
        "aws_lb", "aws_lb_target_group", "aws_lb_listener",
        "aws_security_group",
        "aws_iam_role", "aws_iam_role_policy_attachment", "aws_iam_policy",
        "aws_vpc", "aws_subnet", "aws_internet_gateway",
        "aws_route_table", "aws_route_table_association",
        "aws_cloudwatch_log_group",
    ),
    # ── AWS — Lambda (HTTP API) ─────────────────────────────────────────
    ("aws", "lambda"): (
        "aws_lambda_function", "aws_apigatewayv2_api", "aws_apigatewayv2_stage",
        "aws_iam_role", "aws_iam_role_policy_attachment",
        "aws_cloudwatch_log_group",
    ),
    # ── AWS — Lambda on a cron schedule (EventBridge rule) ──────────────
    ("aws", "eventbridge_lambda"): (
        "aws_lambda_function",
        "aws_iam_role", "aws_iam_role_policy_attachment", "aws_iam_policy",
        "aws_cloudwatch_log_group",
        "aws_cloudwatch_event_rule", "aws_cloudwatch_event_target",
        "aws_lambda_permission",
    ),
    # ── AWS — WebSocket-style API Gateway → Lambda ──────────────────────
    ("aws", "apigw_ws_lambda"): (
        "aws_lambda_function",
        "aws_apigatewayv2_api", "aws_apigatewayv2_route",
        "aws_apigatewayv2_integration", "aws_apigatewayv2_stage",
        "aws_iam_role", "aws_iam_role_policy_attachment",
        "aws_cloudwatch_log_group", "aws_lambda_permission",
    ),
    # ── AWS — Next.js SSR via Lambda@Edge behind CloudFront ─────────────
    ("aws", "lambda_edge"): (
        "aws_lambda_function",
        "aws_iam_role", "aws_iam_role_policy_attachment",
        "aws_cloudwatch_log_group",
        "aws_cloudfront_distribution",
        "aws_cloudfront_origin_access_control",
        "aws_s3_bucket",        # static-asset origin
        "aws_acm_certificate",
        "aws_route53_record",
    ),
    # ── AWS — static SPA (S3 + CloudFront + ACM + Route 53) ─────────────
    ("aws", "s3_cloudfront"): (
        "aws_s3_bucket",
        "aws_s3_bucket_versioning",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_policy",
        "aws_cloudfront_distribution",
        "aws_cloudfront_origin_access_control",
        "aws_acm_certificate",
        "aws_route53_record",
    ),
    # ── AWS — batch workloads ───────────────────────────────────────────
    ("aws", "aws_batch"): (
        "aws_batch_compute_environment",
        "aws_batch_job_queue",
        "aws_batch_job_definition",
        "aws_iam_role", "aws_iam_role_policy_attachment",
        "aws_security_group",
        "aws_cloudwatch_log_group",
    ),
    # ── AWS — managed ML inference endpoint ─────────────────────────────
    ("aws", "sagemaker_endpoint"): (
        "aws_sagemaker_model",
        "aws_sagemaker_endpoint_configuration",
        "aws_sagemaker_endpoint",
        "aws_iam_role", "aws_iam_role_policy_attachment",
        "aws_cloudwatch_log_group",
    ),
    # ── AWS — managed ECR registry ──────────────────────────────────────
    ("aws", "ecr_registry"): (
        "aws_ecr_repository", "aws_ecr_lifecycle_policy",
    ),

    # ── Azure — container apps (long-running) ───────────────────────────
    ("azurerm", "azure_container_apps"): (
        "azurerm_resource_group",
        "azurerm_container_app_environment", "azurerm_container_app",
        "azurerm_log_analytics_workspace",
        "azurerm_virtual_network", "azurerm_subnet",
    ),
    # ── Azure — function apps ───────────────────────────────────────────
    ("azurerm", "azure_functions"): (
        "azurerm_resource_group",
        "azurerm_linux_function_app", "azurerm_service_plan",
        "azurerm_storage_account",
        "azurerm_application_insights",
    ),
    # ── Azure — Container App Jobs (batch / scheduled) ──────────────────
    ("azurerm", "container_app_job"): (
        "azurerm_resource_group",
        "azurerm_container_app_environment",
        "azurerm_container_app_job",
        "azurerm_log_analytics_workspace",
    ),
    # ── Azure — Logic Apps (cron via recurrence) ────────────────────────
    ("azurerm", "logic_app_recurrence"): (
        "azurerm_resource_group",
        "azurerm_logic_app_workflow",
        "azurerm_logic_app_trigger_recurrence",
    ),
    # ── Azure — Static Web Apps ─────────────────────────────────────────
    ("azurerm", "static_web_apps"): (
        "azurerm_resource_group",
        "azurerm_static_site",
    ),
    # ── Azure — managed ML endpoint ─────────────────────────────────────
    ("azurerm", "aml_endpoint"): (
        "azurerm_resource_group",
        "azurerm_machine_learning_workspace",
        "azurerm_machine_learning_compute_cluster",
        "azurerm_application_insights",
        "azurerm_key_vault",
        "azurerm_storage_account",
    ),
    # ── Azure — container registry ──────────────────────────────────────
    ("azurerm", "acr_registry"): (
        "azurerm_resource_group",
        "azurerm_container_registry",
    ),

    # ── GCP — Cloud Run (long-running) ──────────────────────────────────
    ("google", "cloud_run"): (
        "google_cloud_run_v2_service",
        "google_cloud_run_v2_service_iam_member",
        "google_compute_network", "google_compute_subnetwork",
        "google_service_account",
    ),
    # ── GCP — Cloud Functions (HTTP) ────────────────────────────────────
    ("google", "gcp_functions"): (
        "google_cloudfunctions2_function", "google_storage_bucket",
        "google_service_account",
    ),
    # ── GCP — Cloud Run Jobs (batch) ────────────────────────────────────
    ("google", "cloud_run_jobs"): (
        "google_cloud_run_v2_job",
        "google_service_account",
    ),
    # ── GCP — Cloud Scheduler → Cloud Run Job (cron) ────────────────────
    ("google", "cloud_scheduler_run"): (
        "google_cloud_run_v2_job",
        "google_cloud_scheduler_job",
        "google_service_account",
    ),
    # ── GCP — static SPA (GCS + Cloud CDN + managed cert) ───────────────
    ("google", "gcs_cdn"): (
        "google_storage_bucket",
        "google_storage_bucket_iam_member",
        "google_compute_backend_bucket",
        "google_compute_url_map",
        "google_compute_target_https_proxy",
        "google_compute_global_forwarding_rule",
        "google_compute_managed_ssl_certificate",
    ),
    # ── GCP — Vertex AI endpoint ────────────────────────────────────────
    ("google", "vertex_endpoint"): (
        "google_vertex_ai_endpoint",
        "google_vertex_ai_model",
        "google_service_account",
    ),
    # ── GCP — Artifact Registry ─────────────────────────────────────────
    ("google", "gar_registry"): (
        "google_artifact_registry_repository",
    ),
}


# ── (provider, CloudResourceRef.kind) → companion resources to fetch ────────
# These augment the bare resource TYPE recorded in `RESOURCE_KIND_TO_TF`
# (iam_catalog.py) with the LIFECYCLE resources Terraform actually needs to
# deploy that primitive safely (versioning, encryption, public-access-block,
# secret_version, etc.).  Indexed when the architecture report's
# `required_cloud_resources` contains a matching kind.
_CLOUD_RESOURCE_KIND_STACK: dict[tuple[str, str], tuple[str, ...]] = {
    # ── AWS ──
    ("aws", "s3_bucket"): (
        "aws_s3_bucket",
        "aws_s3_bucket_versioning",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_public_access_block",
    ),
    ("aws", "sqs_queue"): (
        "aws_sqs_queue",
    ),
    ("aws", "sns_topic"): (
        "aws_sns_topic",
    ),
    ("aws", "dynamodb_table"): (
        "aws_dynamodb_table",
    ),
    ("aws", "secrets_manager_secret"): (
        "aws_secretsmanager_secret", "aws_secretsmanager_secret_version",
    ),
    ("aws", "ssm_parameter"): (
        "aws_ssm_parameter",
    ),
    ("aws", "kms_key"): (
        "aws_kms_key", "aws_kms_alias",
    ),
    ("aws", "ses_domain"): (
        "aws_ses_domain_identity", "aws_ses_domain_dkim",
    ),
    ("aws", "ecr_repository"): (
        "aws_ecr_repository", "aws_ecr_lifecycle_policy",
    ),
    ("aws", "eventbridge_rule"): (
        "aws_cloudwatch_event_rule", "aws_cloudwatch_event_target",
    ),
    # ── Azure ──
    ("azurerm", "blob_container"): (
        "azurerm_storage_account", "azurerm_storage_container",
    ),
    ("azurerm", "servicebus_queue"): (
        "azurerm_servicebus_namespace", "azurerm_servicebus_queue",
    ),
    ("azurerm", "servicebus_topic"): (
        "azurerm_servicebus_namespace", "azurerm_servicebus_topic",
        "azurerm_servicebus_subscription",
    ),
    ("azurerm", "eventgrid_topic"): (
        "azurerm_eventgrid_topic",
    ),
    ("azurerm", "key_vault_secret"): (
        "azurerm_key_vault", "azurerm_key_vault_secret",
    ),
    ("azurerm", "cosmos_container"): (
        "azurerm_cosmosdb_account", "azurerm_cosmosdb_sql_database",
        "azurerm_cosmosdb_sql_container",
    ),
    # ── GCP ──
    ("google", "gcs_bucket"): (
        "google_storage_bucket",
    ),
    ("google", "pubsub_topic"): (
        "google_pubsub_topic",
    ),
    ("google", "pubsub_subscription"): (
        "google_pubsub_subscription",
    ),
    ("google", "secret_manager_secret"): (
        "google_secret_manager_secret", "google_secret_manager_secret_version",
    ),
    ("google", "firestore_collection"): (
        "google_firestore_database",
    ),
}

@dataclass
class ResourceResult:
    resource: str
    description: str 
    required_args: list[str]
    optional_args: list[str]
    dependencies: list[str]
    example_hcl: list[dict]
    score: float #cosine similarity score

@dataclass
class ModuleResult:
    source: str
    description: str
    provider: str
    version: str
    required_inputs: list[dict]   # [{name, type}, ...]
    optional_inputs: list[str]
    score: float

@dataclass
class RAGContext:
    query: str
    provider: str
    resources: list[ResourceResult]
    modules: list[ModuleResult]
    # Subset of `resources` that came from a per-service / fixed / kind
    # stack rather than a similarity hit.  These are non-negotiable —
    # the formatter renders them as a MUST-emit list at the top of the
    # schema section so the LLM treats them as requirements, not
    # "examples to consult."
    must_keep_names: list[str] = field(default_factory=list)

class NaiveRAGRetriever:
    def __init__(self):
        embedding_fn = SentenceTransformerEmbeddingFunction(
            model_name=EMBEDDING_MODEL
        )
        client = chromadb.PersistentClient(path=VECTOR_DB_PATH)
        self.collection = client.get_collection(
            name=COLLECTION_NAME,
            embedding_function=embedding_fn
        )
        # Pre-load the full list of resource names per provider so the
        # validate/fix loop can suggest close matches when the LLM invents
        # a resource type (e.g. `aws_docdb_instance` → `aws_docdb_cluster_instance`).
        self._resource_index: dict[str, list[str]] = {}
        self._load_resource_index()
        logger.info(
            f"[RAG_IaC_Generator] loaded collection {COLLECTION_NAME}"
        )

    def _load_resource_index(self) -> None:
        for p in ("aws", "azurerm", "google"):
            try:
                res = self.collection.get(
                    where={"$and": [
                        {"provider": {"$eq": p}},
                        {"type":     {"$eq": "resource"}},
                    ]},
                    include=["metadatas"],
                )
                names = sorted({
                    (m.get("resource") or "")
                    for m in (res.get("metadatas") or [])
                    if m.get("resource") and m.get("resource") not in _KB_DENYLIST
                })
                self._resource_index[p] = [n for n in names if n]
            except Exception as e:
                logger.warning(
                    f"[RAG_IaC_Generator] resource index load failed for {p}: {e}"
                )
                self._resource_index[p] = []

    @staticmethod
    def _kb_provider(raw) -> str:
        """Cloud name → the provider key the KB is actually indexed under.

        build_rag.py stores every resource/module under the TERRAFORM
        provider name — 'aws' / 'azurerm' / 'google'.  The pipeline passes
        the CLOUD name — 'aws' / 'azure' / 'gcp'.  Without this mapping the
        `where={"provider": ...}` filter never matched for Azure or GCP, so
        RAG silently returned nothing for two of the three clouds.
        """
        p = str(getattr(raw, "value", raw) or "").lower()
        if "azur" in p:
            return "azurerm"
        if "gcp" in p or "google" in p:
            return "google"
        return "aws"

    def retrieve(self, architecture: ArchitectureReport, cloud: CloudSelection | None,
                 n_modules: int = 4, compute_platform: str = "",
                 *, service_platforms: dict[str, str] | None = None,
                 cloud_resource_kinds: list[str] | None = None) -> RAGContext:
        """Retrieve the schema set the iac_generator's prompt needs.

        Phase-3 additions:
          * `service_platforms` — proposed_architecture.service_platforms,
            a dict mapping service_name → platform slug.  Each unique
            non-EXCLUDE platform value adds its `_REQUIRED_STACK` entry
            to `must_keep`.  This is how mixed-workload deployments (a
            STATIC_SITE + a Lambda cron + an ECS service in one repo)
            get their full schema in front of the LLM in one shot.
          * `cloud_resource_kinds` — distinct `CloudResourceRef.kind`
            values from `architecture.required_cloud_resources`.  Each
            adds the kind's lifecycle resources (e.g. `s3_bucket` →
            versioning / encryption / public-access-block).
        """
        provider = self._kb_provider(cloud.recommended if cloud else "aws")
        seen: set[str] = set()
        must_keep: list[ResourceResult] = []   # per-service + fixed stack — exempt from cap
        extras:    list[ResourceResult] = []   # similarity hits — capped
        # Names from stacks that the KB couldn't supply a schema for.  We
        # still surface them in the MUST-emit list of the formatted prompt
        # so the LLM sees the requirement (otherwise an incomplete KB
        # silently drops half the platform stack — e.g. S3 bucket
        # versioning / encryption / public-access-block / Route 53 record).
        # Re-running `python scripts/build_rag.py` is the proper fix.
        kb_missing_names: list[str] = []

        def _pull_stack(stack_entries: tuple[str, ...], origin: str) -> None:
            for resource_name in stack_entries:
                if resource_name in seen:
                    continue
                r = self.retrieve_by_exact_name(resource_name, provider)
                if r:
                    seen.add(r.resource)
                    must_keep.append(r)
                else:
                    seen.add(resource_name)
                    kb_missing_names.append(resource_name)
                    logger.warning(
                        "[RAG_IaC_Generator] %s stack entry not in KB: %s "
                        "(LLM will see the name in MUST-emit list, but no schema — "
                        "rebuild the KB to pick it up)",
                        origin, resource_name,
                    )

        # ── 1. Per external service ──────────────────────────────────────────
        # Preferred path: pull the canonical resource set by exact name from
        # _MANAGED_SERVICE_STACK.  Similarity drifts off the right variant for
        # many managed services (e.g. retrieves aws_docdb_cluster_instance and
        # aws_docdbelastic_cluster but misses aws_docdb_cluster).
        # Fallback path: synonym-augmented similarity search, used when the
        # engine isn't in the stack map.
        for ext_svc in (architecture.external_services or []):
            stack = _managed_stack(provider, ext_svc)
            if stack:
                for resource_name in stack:
                    if resource_name in seen:
                        continue
                    r = self.retrieve_by_exact_name(resource_name, provider)
                    if r:
                        seen.add(r.resource)
                        must_keep.append(r)
                    else:
                        logger.debug(
                            "[RAG_IaC_Generator] managed stack entry not in KB: %s",
                            resource_name,
                        )
                continue
            synonym = _managed_synonym(provider, ext_svc)
            if synonym:
                svc_query = f"{synonym} {provider} managed"
            else:
                svc_query = (
                    f"{ext_svc.type.value} {ext_svc.name} managed service {provider}"
                )
            for r in self.retrieve_resources(svc_query, provider, n=3):
                if r.resource not in seen:
                    seen.add(r.resource)
                    must_keep.append(r)

        # ── 2. Fixed compute / network stack (exact-name fetch) ───────────────
        # Stable boilerplate every deployment on this platform needs.  Pulled
        # by exact name rather than similarity, because similarity routinely
        # misses pieces (e.g. `aws_iam_role_policy_attachment` for ECS) and
        # surfaces noise (e.g. `aws_ecs_express_gateway_service`).
        stack = _REQUIRED_STACK.get((provider, compute_platform or ""), ())
        _pull_stack(stack, "required")

        # ── 2b. Phase-3: union of per-service platform stacks ────────────────
        # When the architecture_proposer locked per-service platforms, pull
        # the boilerplate for EVERY one of them so the LLM has the right
        # schemas for static sites + cron Lambdas + ECS services in ONE
        # generation pass.
        platform_stack_keys: list[str] = []
        for sp in (service_platforms or {}).values():
            if sp and sp != "EXCLUDE" and sp != compute_platform:
                platform_stack_keys.append(sp)
        for slug in sorted(set(platform_stack_keys)):
            extra_stack = _REQUIRED_STACK.get((provider, slug), ())
            if extra_stack:
                _pull_stack(extra_stack, f"per-service[{slug}]")
            else:
                logger.debug(
                    "[RAG_IaC_Generator] no _REQUIRED_STACK entry for (%s,%s)",
                    provider, slug,
                )

        # ── 2c. Phase-3: per-kind lifecycle resources from required_cloud_resources ─
        # A `CloudResourceRef.kind='s3_bucket'` needs versioning / encryption
        # / public-access-block in addition to the bare bucket resource;
        # without these the deployment is technically valid but unsafe.
        for kind in sorted(set(cloud_resource_kinds or [])):
            extra_stack = _CLOUD_RESOURCE_KIND_STACK.get((provider, kind), ())
            if extra_stack:
                _pull_stack(extra_stack, f"resource-kind[{kind}]")

        # ── 3. Cluster / compute similarity (secondary — picks up anything
        #      the fixed stack missed) ─────────────────────────────────────────
        arch_type = getattr(architecture.architecture_type, "value", str(architecture.architecture_type))
        if compute_platform:
            cluster_query = f"{compute_platform} {provider} workload deployment"
        else:
            cluster_query = f"{arch_type} container workload deployment {provider}"
        cluster_n = 2 if stack else 3
        for r in self.retrieve_resources(cluster_query, provider, n=cluster_n):
            if r.resource not in seen:
                seen.add(r.resource)
                extras.append(r)

        # ── 4. Networking boilerplate (secondary) ─────────────────────────────
        if not stack:
            net_query = f"virtual network vpc vnet subnet {provider}"
            for r in self.retrieve_resources(net_query, provider, n=2):
                if r.resource not in seen:
                    seen.add(r.resource)
                    extras.append(r)

        # ── 5. Filter extras by compute-platform compatibility ────────────────
        if compute_platform:
            before = len(extras)
            extras = [
                r for r in extras
                if _is_platform_compatible(r.resource, compute_platform)
            ]
            if before != len(extras):
                logger.info(
                    "[RAG_IaC_Generator] platform=%s filtered %d incompatible resources",
                    compute_platform, before - len(extras),
                )

        # Rerank extras by similarity and cap.  must_keep is always
        # included in full (Phase-3 deployments can legitimately produce
        # 20-30 must-keep entries spanning multiple platforms and the
        # prompt should reflect that — schema bloat there is far better
        # than the LLM hallucinating arguments).  Extras are bounded so
        # similarity noise can't eclipse must_keep.
        extras.sort(key=lambda r: r.score)
        extras_budget = (
            min(_EXTRAS_BUDGET, max(0, _MAX_RAG_RESOURCES - len(must_keep)))
            if len(must_keep) < _MAX_RAG_RESOURCES
            else _EXTRAS_BUDGET
        )
        all_resources = must_keep + extras[:extras_budget]

        # ── 5. Modules (cluster-level) ────────────────────────────────────────
        modules = self.retrieve_modules(cluster_query, provider, n_modules)

        summary_query = self._summary_query(architecture, provider)
        # The summary query is a human-readable label only — it is never sent
        # to chroma. The real signal here is which resources were actually
        # retrieved, broken down by how they got in.
        logger.info(
            "[RAG_IaC_Generator] provider=%s platform=%s ext_svcs=%d "
            "must_keep=%d extras=%d modules=%d | label=%r",
            provider,
            compute_platform or "-",
            len(architecture.external_services or []),
            len(must_keep),
            len(all_resources) - len(must_keep),
            len(modules),
            summary_query,
        )
        if all_resources:
            logger.info(
                "[RAG_IaC_Generator] retrieved: %s",
                ", ".join(r.resource for r in all_resources),
            )
        return RAGContext(
            query=summary_query,
            provider=provider,
            resources=all_resources,
            modules=modules,
            # `kb_missing_names` survive into the MUST-emit list even
            # though their schemas aren't in the KB — the LLM at least
            # knows to emit them.
            must_keep_names=[r.resource for r in must_keep] + kb_missing_names,
        )

    def _summary_query(self, architecture: ArchitectureReport, provider: str) -> str:
        """Human-readable summary used only for logging."""
        parts = []
        if architecture.primary_language:
            parts.append(architecture.primary_language)
        arch_type = getattr(architecture.architecture_type, "value", str(architecture.architecture_type))
        parts.append(arch_type)
        if architecture.external_services:
            parts.append("with " + ", ".join(s.name for s in architecture.external_services))
        parts.append(f"on {provider}")
        return " ".join(parts)

    def format_for_prompt(self, context: RAGContext) -> str:
        sections = []
        # Render the MUST-emit list BEFORE the schemas so the LLM reads it
        # first.  Without this header the LLM keeps treating the schema
        # section as "examples to consult" and silently drops half of the
        # required platform stack (S3 bucket versioning, public-access-block,
        # CloudFront OAC, ACM cert + DNS validation, NAT gateway …).
        if context.must_keep_names:
            sections.append(
                self._format_must_emit(context.must_keep_names, context.resources)
            )
        if context.resources:
            sections.append(self.format_resources(context.resources))
        if context.modules:
            sections.append(self.format_modules(context.modules))
        if not sections:
            return "No relevant documentation found."
        return "\n".join(sections)

    def _format_must_emit(
        self, names: list[str],
        resources_with_schema: list["ResourceResult"] | None = None,
    ) -> str:
        """Hard-contract callout: every type below MUST appear in main.tf.

        Stack entries whose schemas aren't in the local KB are annotated
        — the LLM is still expected to emit them, just using its
        training-data knowledge of the resource type for the arguments.
        """
        with_schema_lower = {
            r.resource for r in (resources_with_schema or [])
        }
        annotated_lines: list[str] = []
        for n in sorted(dict.fromkeys(names)):
            if with_schema_lower and n not in with_schema_lower:
                annotated_lines.append(
                    f"- `{n}` _(no schema rendered below — use the official "
                    f"Terraform docs for `{n}` arguments)_"
                )
            else:
                annotated_lines.append(f"- `{n}`")
        return "\n".join([
            "## REQUIRED RESOURCE TYPES — MUST appear in main.tf",
            "",
            "These resource types come from the locked platform stack(s) "
            "and the cloud-resource-kind lifecycle stacks.  Every one of "
            "them must be present in your generated `main.tf`.  Missing "
            "any of them is a generation failure.  Schemas for the entries "
            "with rendered schemas are AUTHORITATIVE; entries marked "
            "_(no schema rendered below)_ still MUST be emitted — fall "
            "back on standard Terraform knowledge for those arguments.",
            "",
            *annotated_lines,
        ])
    
    def _meta_to_resource(self, meta: dict, score: float) -> ResourceResult:
        """Parse a chroma metadata dict into a ResourceResult. JSON fields are
        decoded defensively; a single malformed entry should not poison the
        whole retrieval."""
        rname = meta.get("resource", "unknown")
        def _safe_json(field: str) -> list:
            raw = meta.get(field, "[]")
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                logger.warning(
                    f"[RAG_IaC_Generator] failed to parse {field} for {rname}"
                )
                return []
        return ResourceResult(
            resource      = meta.get("resource", ""),
            description   = meta.get("description", ""),
            required_args = _safe_json("required_args"),
            optional_args = _safe_json("optional_args"),
            dependencies  = _safe_json("dependencies"),
            example_hcl   = _safe_json("named_examples"),
            score         = score,
        )

    def retrieve_resources(self, query: str, provider: str, n: int) -> list[ResourceResult]:
        try:
            # Over-fetch so denylist filtering still leaves `n` usable hits.
            results = self.collection.query(
                query_texts=[query],
                n_results=n + len(_KB_DENYLIST),
                where={"$and": [
                    {"provider": {"$eq": provider}},
                    {"type": {"$eq": "resource"}}
                ]}
            )
        except Exception as e:
            logger.error(f"[RAG_IaC_Generator] resource retrieval failed: {e}")
            return []

        resources: list[ResourceResult] = []
        for i, meta in enumerate(results["metadatas"][0]):
            if meta.get("resource") in _KB_DENYLIST:
                continue
            resources.append(self._meta_to_resource(meta, results["distances"][0][i]))
            if len(resources) >= n:
                break
        return resources

    def retrieve_by_exact_name(self, resource_name: str,
                               provider: str) -> ResourceResult | None:
        """Fetch a resource from the KB by its canonical name (e.g.
        `aws_ecs_task_definition`). Returns None when the resource is not
        indexed. Bypasses similarity ranking — used for the deterministic
        compute/network stack and for `retrieve_for_error`."""
        if not resource_name or resource_name in _KB_DENYLIST:
            return None
        try:
            res = self.collection.get(
                where={"$and": [
                    {"provider": {"$eq": provider}},
                    {"resource": {"$eq": resource_name}},
                    {"type":     {"$eq": "resource"}},
                ]},
                include=["metadatas"],
                limit=1,
            )
        except Exception as e:
            logger.error(
                f"[RAG_IaC_Generator] exact-name fetch failed for {resource_name}: {e}"
            )
            return None
        metas = res.get("metadatas") or []
        if not metas:
            return None
        # score=0.0 — exact match is by definition "closest".
        return self._meta_to_resource(metas[0], score=0.0)

    def _find_resources_by_prefix(self, prefix: str, provider: str,
                                  limit: int = 3) -> list[str]:
        """Return KB resource names sharing the given prefix.  Used to suggest
        close matches when the LLM invents a non-existent resource type."""
        if not prefix:
            return []
        names = self._resource_index.get(provider, [])
        return [n for n in names if n.startswith(prefix)][:limit]

    def retrieve_for_error(self, resource_types: list[str],
                           cloud: CloudSelection | None) -> str:
        """Targeted lookup for the validate/fix loop: given the resource types
        named in a validation error, fetch their correct schema from the KB
        so the fix prompt is grounded in real argument lists.

        Resolution order per resource type:
          1. exact name (handles correct-but-mis-argued resources)
          2. same-prefix neighbours (handles invented names like
             `aws_docdb_instance` → `aws_docdb_cluster_instance`)
          3. similarity search (last-resort fuzzy fallback)
        """
        if not resource_types:
            return ""
        provider = self._kb_provider(cloud.recommended if cloud else "aws")
        seen: set[str] = set()
        hits: list[ResourceResult] = []
        for rt in resource_types[:4]:
            # 1) exact name
            exact = self.retrieve_by_exact_name(rt, provider)
            if exact and exact.resource not in seen:
                seen.add(exact.resource)
                hits.append(exact)
                continue
            # 2) close-name neighbours — share the same prefix up to the last "_"
            prefix = rt.rsplit("_", 1)[0] + "_" if "_" in rt else rt
            added_close = 0
            for candidate in self._find_resources_by_prefix(prefix, provider, limit=3):
                if candidate in seen:
                    continue
                cand = self.retrieve_by_exact_name(candidate, provider)
                if cand:
                    seen.add(candidate)
                    hits.append(cand)
                    added_close += 1
            if added_close:
                continue
            # 3) similarity fallback — only when neither exact nor close-name worked
            for r in self.retrieve_resources(rt, provider, n=1):
                if r.resource and r.resource not in seen:
                    seen.add(r.resource)
                    hits.append(r)
        return self.format_resources(hits) if hits else ""

    def retrieve_modules(self, query: str, provider: str, n: int) -> list[ModuleResult]:
        try:
            results = self.collection.query(
                query_texts = [query],
                n_results   = n,
                where       = {"$and": [
                    {"provider": {"$eq": provider}},
                    {"type":     {"$eq": "module"}},
                ]},
            )
        except Exception as e:
            logger.error(f"[RAG_IaC_Generator] module retrieval failed: {e}")
            return []
        
        modules = []
        for i, meta in enumerate(results["metadatas"][0]):
            try:
                required_inputs = json.loads(meta.get("required_inputs", "[]"))
            except (json.JSONDecodeError, ValueError):
                required_inputs = []
            try:
                optional_inputs = json.loads(meta.get("optional_inputs", "[]"))
            except (json.JSONDecodeError, ValueError):
                optional_inputs = []
            modules.append(ModuleResult(
                source          = meta.get("source", ""),
                description     = meta.get("description", ""),
                provider        = meta.get("provider", ""),
                version         = meta.get("version", ""),
                required_inputs = required_inputs,
                optional_inputs = optional_inputs,
                score           = results["distances"][0][i],
            ))
        return modules
    
    def format_resources(self, resources: list[ResourceResult]) -> str:
        """Authoritative schema-style rendering.

        The previous format read like documentation ("here are some
        relevant resources, see also..."). The LLM treated the listed
        args as suggestions and routinely invented others.  This format
        states the contract instead: the listed args are the ONLY valid
        top-level arguments; everything else is a hallucination.
        """
        lines = [
            "## Resource Schemas (AUTHORITATIVE — treat as a hard contract)",
            "",
            "For each resource type below, the arguments listed under "
            "**Required** and **Optional** are the COMPLETE set of valid "
            "top-level arguments. If an argument is not listed, it does NOT "
            "exist on that resource — do not write it. Every **Required** "
            "argument MUST appear in your block. Nested blocks (e.g. "
            "`network_interface { ... }`) are not listed here; consult the "
            "provider docs only if a worked example below shows one.",
            "",
        ]
        for r in resources:
            lines.append(f"### `{r.resource}`")
            if r.description:
                lines.append(f"_{r.description}_")
            if r.required_args:
                req_n = len(r.required_args)
                lines.append(
                    f"**Required ({req_n}):** "
                    + ", ".join(f"`{a}`" for a in r.required_args)
                )
            else:
                lines.append("**Required:** (none)")
            if r.optional_args:
                shown = r.optional_args[:30]
                extra = len(r.optional_args) - len(shown)
                tail = f" _(+{extra} more — also valid)_" if extra > 0 else ""
                lines.append(
                    f"**Optional:** "
                    + ", ".join(f"`{a}`" for a in shown)
                    + tail
                )
            if r.dependencies:
                lines.append(
                    "**Typically wired with:** "
                    + ", ".join(f"`{d}`" for d in r.dependencies)
                )
            for ex in r.example_hcl[:_MAX_EXAMPLES_PER_RESOURCE]:
                lines.append(f"\n_Worked example — {ex['title']}:_")
                lines.append(f"```hcl\n{ex['code']}\n```")
            lines.append("")
        return "\n".join(lines)
    
    def format_modules(self, modules: list[ModuleResult]) -> str:
        lines = [
            "## Verified Terraform Registry Modules",
            "Prefer a verified module over hand-writing the equivalent "
            "resources — it is a vetted, plan-clean composition. If you use "
            "one, copy the `source` and `version` EXACTLY and set EVERY "
            "required input listed.",
            "",
        ]
        for m in modules:
            if not m.source:
                continue
            mod_name = m.source.split("/")[1] if "/" in m.source else m.source
            mod_name = mod_name.replace("-", "_")
            lines.append(f"### `{m.source}`")
            if m.description:
                lines.append(m.description)
            lines.append("```hcl")
            lines.append(f'module "{mod_name}" {{')
            lines.append(f'  source  = "{m.source}"')
            if m.version:
                lines.append(f'  version = "{m.version}"')
            if m.required_inputs:
                req = ", ".join(
                    f'{i.get("name")} ({i.get("type", "string")})'
                    for i in m.required_inputs
                )
                lines.append(f"  # Required — you MUST set every one of these:")
                lines.append(f"  #   {req}")
            if m.optional_inputs:
                lines.append(
                    "  # Optional (set as needed): "
                    + ", ".join(m.optional_inputs[:12])
                )
            lines.append("}")
            lines.append("```")
            lines.append("")
        return "\n".join(lines)