"""Cloud-SDK call → (resource kind, IAM actions, Terraform type) catalog.

Single source of truth for "the application's source code calls SDK X,
which means it needs cloud resource Y and IAM permission Z."  Every
resolver that detects named cloud resources (Phase 2 / Track A and most
of the integration tracks) reads from this module.

The catalog is deliberately regex-based for the first cut.  Real AST
parsing is more accurate but per-language; regex on raw source covers
~90% of realistic call shapes across Python / JS / TS / Go / Java in
~5% of the implementation cost.  Where regex can't extract the resource
name (env-var-driven names, complex expressions), the hit is still
recorded with `name=""` so the resolver can prompt the operator or fall
back to env-var-name conventions.

Adding a new SDK: append a `ResourcePattern` entry to `SDK_PATTERNS`.
Adding a new cloud resource: also add an entry in `RESOURCE_KIND_TO_TF`
so the iac_generator knows which Terraform resource to emit.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import re

# ── Type definitions ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ResourcePattern:
    """A single SDK call shape we recognise.

    Fields:
      kind         — `CloudResourceRef.kind` value (must be in the schema's
                     `_ALLOWED_RESOURCE_KINDS` set).
      provider     — 'aws' | 'azure' | 'gcp'
      iam          — IAM action(s) the call implies (e.g. ('s3:PutObject',))
      name_group   — regex group index that captures the resource name; 0
                     when the call site doesn't expose the name directly.
      arg_keyword  — for kwarg-style call sites (boto3) the keyword
                     argument that holds the name (`Bucket`, `QueueUrl`).
                     Resolved by a second regex pass on the same line.
      sdk_label    — human label for logging ("boto3.S3", "@aws-sdk", …).
    """
    kind:        str
    provider:    str
    iam:         tuple[str, ...]
    name_group:  int = 0
    arg_keyword: str = ""
    sdk_label:   str = ""


@dataclass
class ScanHit:
    """One detected SDK call site.  Aggregated into `CloudResourceRef`
    entries by the cloud_sdk_resolver (Phase 2)."""
    kind:         str
    provider:     str
    iam_actions:  tuple[str, ...]
    resource_name: str       # "" when not extractable
    env_var_ref:  str        # populated when name came from `os.environ[…]`
    file:         str
    line:         int
    snippet:      str
    sdk_label:    str
    # How this hit was detected.  "callsite" = source-code SDK call
    # (this module's `scan`); "dependency" = Module A manifest match;
    # "declarative" = Module B IaC reader.  The cloud_sdk_resolver uses
    # this to decide whether anonymous (name-less, env-less) resources
    # may be consolidated: pure call-site anonymous hits in different
    # files stay separate (could be distinct un-named resources), but a
    # dependency/declarative anonymous hit represents a singular
    # service-kind the app uses and merges with its peers.
    detection_source: str = "callsite"


# ── Helper regex fragments ───────────────────────────────────────────────────
# Capture an arg value in the same line: either a quoted literal or an
# env-var lookup. We try the literal form first; the env-var fallback is
# applied in a second pass so the same `arg_keyword` definition covers both.
_QUOTED  = r"""['"]([^'"]+)['"]"""
_ENVVAR  = r"(?:os\.environ(?:\.get)?\[?\(?['\"]([A-Z_][A-Z0-9_]*)['\"]|"        \
           r"process\.env\.([A-Z_][A-Z0-9_]*)|"                                  \
           r"settings\.([A-Z_][A-Z0-9_]*))"


# ── SDK patterns ─────────────────────────────────────────────────────────────
# Patterns are RAW REGEX strings keyed against the catalog entry.  Each
# entry is matched line-by-line against the source; the `arg_keyword`
# field, when set, drives a second-pass scan on the matched line to pull
# the resource name from `Bucket="…"` or `Bucket=os.environ["X"]`.

SDK_PATTERNS: dict[str, ResourcePattern] = {
    # ─────────────────────────────────────────────────────────────────
    # AWS / boto3 — Python
    # ─────────────────────────────────────────────────────────────────
    # S3
    r"\.put_object\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:PutObject",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),
    r"\.upload_file(?:obj)?\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:PutObject",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),
    r"\.get_object\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:GetObject",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),
    r"\.download_file(?:obj)?\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:GetObject",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),
    r"\.list_objects(?:_v2)?\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:ListBucket",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),
    r"\.delete_object\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:DeleteObject",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),
    r"\.generate_presigned_url\s*\(":
        ResourcePattern("s3_bucket", "aws", ("s3:GetObject",),
                        arg_keyword="Bucket", sdk_label="boto3.S3"),

    # SQS
    r"\.send_message\s*\(":
        ResourcePattern("sqs_queue", "aws", ("sqs:SendMessage",),
                        arg_keyword="QueueUrl", sdk_label="boto3.SQS"),
    r"\.receive_message\s*\(":
        ResourcePattern("sqs_queue", "aws", ("sqs:ReceiveMessage",
                                              "sqs:DeleteMessage"),
                        arg_keyword="QueueUrl", sdk_label="boto3.SQS"),
    r"\.send_message_batch\s*\(":
        ResourcePattern("sqs_queue", "aws", ("sqs:SendMessage",),
                        arg_keyword="QueueUrl", sdk_label="boto3.SQS"),

    # SNS
    r"\.publish\s*\(.*TopicArn":
        ResourcePattern("sns_topic", "aws", ("sns:Publish",),
                        arg_keyword="TopicArn", sdk_label="boto3.SNS"),
    r"\.subscribe\s*\(.*TopicArn":
        ResourcePattern("sns_topic", "aws", ("sns:Subscribe",),
                        arg_keyword="TopicArn", sdk_label="boto3.SNS"),

    # DynamoDB
    r"\.put_item\s*\(":
        ResourcePattern("dynamodb_table", "aws", ("dynamodb:PutItem",),
                        arg_keyword="TableName", sdk_label="boto3.DynamoDB"),
    r"\.get_item\s*\(":
        ResourcePattern("dynamodb_table", "aws", ("dynamodb:GetItem",),
                        arg_keyword="TableName", sdk_label="boto3.DynamoDB"),
    r"\.query\s*\(.*TableName":
        ResourcePattern("dynamodb_table", "aws", ("dynamodb:Query",),
                        arg_keyword="TableName", sdk_label="boto3.DynamoDB"),
    r"\.scan\s*\(.*TableName":
        ResourcePattern("dynamodb_table", "aws", ("dynamodb:Scan",),
                        arg_keyword="TableName", sdk_label="boto3.DynamoDB"),
    r"\.update_item\s*\(":
        ResourcePattern("dynamodb_table", "aws", ("dynamodb:UpdateItem",),
                        arg_keyword="TableName", sdk_label="boto3.DynamoDB"),
    r"boto3\.resource\(['\"]dynamodb['\"]\)\.Table\(\s*['\"]([^'\"]+)['\"]":
        ResourcePattern("dynamodb_table", "aws",
                        ("dynamodb:GetItem", "dynamodb:PutItem"),
                        name_group=1, sdk_label="boto3.DynamoDB"),

    # Secrets Manager
    r"\.get_secret_value\s*\(":
        ResourcePattern("secrets_manager_secret", "aws",
                        ("secretsmanager:GetSecretValue",),
                        arg_keyword="SecretId", sdk_label="boto3.SecretsManager"),
    r"\.create_secret\s*\(":
        ResourcePattern("secrets_manager_secret", "aws",
                        ("secretsmanager:CreateSecret",),
                        arg_keyword="Name", sdk_label="boto3.SecretsManager"),

    # SSM Parameter Store
    r"\.get_parameter\s*\(":
        ResourcePattern("ssm_parameter", "aws", ("ssm:GetParameter",),
                        arg_keyword="Name", sdk_label="boto3.SSM"),
    r"\.get_parameters\s*\(":
        ResourcePattern("ssm_parameter", "aws", ("ssm:GetParameters",),
                        sdk_label="boto3.SSM"),
    r"\.put_parameter\s*\(":
        ResourcePattern("ssm_parameter", "aws", ("ssm:PutParameter",),
                        arg_keyword="Name", sdk_label="boto3.SSM"),

    # KMS
    r"\.encrypt\s*\(.*KeyId":
        ResourcePattern("kms_key", "aws", ("kms:Encrypt",),
                        arg_keyword="KeyId", sdk_label="boto3.KMS"),
    r"\.decrypt\s*\(":
        ResourcePattern("kms_key", "aws", ("kms:Decrypt",),
                        arg_keyword="KeyId", sdk_label="boto3.KMS"),
    r"\.generate_data_key\s*\(":
        ResourcePattern("kms_key", "aws", ("kms:GenerateDataKey",),
                        arg_keyword="KeyId", sdk_label="boto3.KMS"),

    # SES
    r"\.send_email\s*\(":
        ResourcePattern("ses_domain", "aws", ("ses:SendEmail",),
                        arg_keyword="Source", sdk_label="boto3.SES"),
    r"\.send_raw_email\s*\(":
        ResourcePattern("ses_domain", "aws", ("ses:SendRawEmail",),
                        sdk_label="boto3.SES"),
    r"\.verify_email_identity\s*\(":
        ResourcePattern("ses_identity", "aws", ("ses:VerifyEmailIdentity",),
                        arg_keyword="EmailAddress", sdk_label="boto3.SES"),

    # EventBridge / CloudWatch Events
    r"\.put_events\s*\(":
        ResourcePattern("eventbridge_bus", "aws", ("events:PutEvents",),
                        sdk_label="boto3.EventBridge"),
    r"\.put_rule\s*\(":
        ResourcePattern("eventbridge_rule", "aws", ("events:PutRule",),
                        arg_keyword="Name", sdk_label="boto3.EventBridge"),

    # Bedrock (GenAI) — boto3
    r"\.invoke_model(?:_with_response_stream)?\s*\(":
        ResourcePattern("bedrock_model", "aws", ("bedrock:InvokeModel",),
                        sdk_label="boto3.Bedrock"),
    r"\.converse(?:_stream)?\s*\(":
        ResourcePattern("bedrock_model", "aws", ("bedrock:InvokeModel",),
                        sdk_label="boto3.Bedrock"),
    # Bedrock (GenAI) — AppSync JS resolver over an HTTP data source.
    # Amplify GenAI samples back a custom resolver with an HTTP data
    # source to the Bedrock runtime endpoint; the resolver code does
    # `resourcePath: "/model/<modelId>/invoke"` instead of an SDK call.
    # AppSync's service role still needs bedrock:InvokeModel.
    r"/model/[\w.\-:]+/invoke(?:-with-response-stream)?\b":
        ResourcePattern("bedrock_model", "aws", ("bedrock:InvokeModel",),
                        sdk_label="appsync.bedrock.http"),

    # ─────────────────────────────────────────────────────────────────
    # AWS / @aws-sdk/client-* — JS/TS
    # ─────────────────────────────────────────────────────────────────
    r"new\s+PutObjectCommand\s*\(\s*\{":
        ResourcePattern("s3_bucket", "aws", ("s3:PutObject",),
                        arg_keyword="Bucket", sdk_label="@aws-sdk.S3"),
    r"new\s+GetObjectCommand\s*\(\s*\{":
        ResourcePattern("s3_bucket", "aws", ("s3:GetObject",),
                        arg_keyword="Bucket", sdk_label="@aws-sdk.S3"),
    r"new\s+DeleteObjectCommand\s*\(\s*\{":
        ResourcePattern("s3_bucket", "aws", ("s3:DeleteObject",),
                        arg_keyword="Bucket", sdk_label="@aws-sdk.S3"),
    r"new\s+ListObjectsV2Command\s*\(\s*\{":
        ResourcePattern("s3_bucket", "aws", ("s3:ListBucket",),
                        arg_keyword="Bucket", sdk_label="@aws-sdk.S3"),
    r"new\s+SendMessageCommand\s*\(\s*\{":
        ResourcePattern("sqs_queue", "aws", ("sqs:SendMessage",),
                        arg_keyword="QueueUrl", sdk_label="@aws-sdk.SQS"),
    r"new\s+ReceiveMessageCommand\s*\(\s*\{":
        ResourcePattern("sqs_queue", "aws", ("sqs:ReceiveMessage",
                                              "sqs:DeleteMessage"),
                        arg_keyword="QueueUrl", sdk_label="@aws-sdk.SQS"),
    r"new\s+PublishCommand\s*\(\s*\{":
        ResourcePattern("sns_topic", "aws", ("sns:Publish",),
                        arg_keyword="TopicArn", sdk_label="@aws-sdk.SNS"),
    r"new\s+GetSecretValueCommand\s*\(\s*\{":
        ResourcePattern("secrets_manager_secret", "aws",
                        ("secretsmanager:GetSecretValue",),
                        arg_keyword="SecretId", sdk_label="@aws-sdk.SecretsManager"),
    r"new\s+(?:GetItemCommand|PutItemCommand|QueryCommand|ScanCommand)\s*\(\s*\{":
        ResourcePattern("dynamodb_table", "aws",
                        ("dynamodb:GetItem", "dynamodb:PutItem",
                         "dynamodb:Query", "dynamodb:Scan"),
                        arg_keyword="TableName", sdk_label="@aws-sdk.DynamoDB"),
    r"new\s+SendEmailCommand\s*\(\s*\{":
        ResourcePattern("ses_domain", "aws", ("ses:SendEmail",),
                        arg_keyword="Source", sdk_label="@aws-sdk.SES"),
    r"new\s+PutEventsCommand\s*\(\s*\{":
        ResourcePattern("eventbridge_bus", "aws", ("events:PutEvents",),
                        sdk_label="@aws-sdk.EventBridge"),
    # Bedrock (GenAI) — @aws-sdk/client-bedrock-runtime
    r"new\s+(?:InvokeModel|InvokeModelWithResponseStream|Converse|ConverseStream)Command\s*\(":
        ResourcePattern("bedrock_model", "aws", ("bedrock:InvokeModel",),
                        sdk_label="@aws-sdk.Bedrock"),
    r"new\s+BedrockRuntimeClient\s*\(":
        ResourcePattern("bedrock_model", "aws", ("bedrock:InvokeModel",),
                        sdk_label="@aws-sdk.Bedrock"),

    # ─────────────────────────────────────────────────────────────────
    # Azure SDKs (azure-* for Python, @azure/* for JS)
    # ─────────────────────────────────────────────────────────────────
    # Blob Storage
    rf"get_container_client\s*\(\s*{_QUOTED}":
        ResourcePattern("blob_container", "azure",
                        ("Microsoft.Storage/storageAccounts/blobServices/containers/read",
                         "Microsoft.Storage/storageAccounts/blobServices/containers/write"),
                        name_group=1, sdk_label="azure.storage.blob"),
    rf"getContainerClient\s*\(\s*{_QUOTED}":
        ResourcePattern("blob_container", "azure",
                        ("Microsoft.Storage/storageAccounts/blobServices/containers/read",),
                        name_group=1, sdk_label="@azure/storage-blob"),
    r"\.upload_blob\s*\(":
        ResourcePattern("blob_container", "azure",
                        ("Microsoft.Storage/storageAccounts/blobServices/containers/write",),
                        sdk_label="azure.storage.blob"),
    r"\.download_blob\s*\(":
        ResourcePattern("blob_container", "azure",
                        ("Microsoft.Storage/storageAccounts/blobServices/containers/read",),
                        sdk_label="azure.storage.blob"),

    # Service Bus
    rf"ServiceBusClient.*get_queue_sender\s*\(\s*{_QUOTED}":
        ResourcePattern("servicebus_queue", "azure",
                        ("Microsoft.ServiceBus/namespaces/queues/send/action",),
                        name_group=1, sdk_label="azure.servicebus"),
    rf"ServiceBusClient.*get_queue_receiver\s*\(\s*{_QUOTED}":
        ResourcePattern("servicebus_queue", "azure",
                        ("Microsoft.ServiceBus/namespaces/queues/receive/action",),
                        name_group=1, sdk_label="azure.servicebus"),
    rf"get_topic_sender\s*\(\s*{_QUOTED}":
        ResourcePattern("servicebus_topic", "azure",
                        ("Microsoft.ServiceBus/namespaces/topics/send/action",),
                        name_group=1, sdk_label="azure.servicebus"),

    # Event Grid
    rf"EventGridPublisherClient\s*\(\s*{_QUOTED}":
        ResourcePattern("eventgrid_topic", "azure",
                        ("Microsoft.EventGrid/topics/events/send/action",),
                        name_group=1, sdk_label="azure.eventgrid"),

    # Key Vault
    rf"\.get_secret\s*\(\s*{_QUOTED}":
        ResourcePattern("key_vault_secret", "azure",
                        ("Microsoft.KeyVault/vaults/secrets/getSecret/action",),
                        name_group=1, sdk_label="azure.keyvault.secrets"),
    rf"\.set_secret\s*\(\s*{_QUOTED}":
        ResourcePattern("key_vault_secret", "azure",
                        ("Microsoft.KeyVault/vaults/secrets/setSecret/action",),
                        name_group=1, sdk_label="azure.keyvault.secrets"),

    # Cosmos DB — bound to cosmos-only method names so we don't collide with
    # `azure.storage.blob.get_container_client(...)`, which has the same
    # call shape.  The two SDKs are reliably distinguishable only by the
    # downstream method (upsert_item / query_items vs upload_blob etc.).
    r"\.upsert_item\s*\(":
        ResourcePattern("cosmos_container", "azure",
                        ("Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/write",),
                        sdk_label="azure.cosmos"),
    r"\.read_item\s*\(":
        ResourcePattern("cosmos_container", "azure",
                        ("Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/read",),
                        sdk_label="azure.cosmos"),
    r"\.query_items\s*\(":
        ResourcePattern("cosmos_container", "azure",
                        ("Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/read",),
                        sdk_label="azure.cosmos"),
    rf"\.get_container_client\s*\(\s*{_QUOTED}\s*\).*\.(?:upsert|read|query)_item":
        ResourcePattern("cosmos_container", "azure",
                        ("Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/read",
                         "Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/write"),
                        name_group=1, sdk_label="azure.cosmos"),

    # ─────────────────────────────────────────────────────────────────
    # GCP SDKs (google-cloud-* for Python, @google-cloud/* for JS)
    # ─────────────────────────────────────────────────────────────────
    # Cloud Storage
    rf"storage\.Client\(\)\.bucket\(\s*{_QUOTED}":
        ResourcePattern("gcs_bucket", "gcp",
                        ("storage.objects.get", "storage.objects.create"),
                        name_group=1, sdk_label="google-cloud-storage"),
    rf"storage\.Bucket\(\s*{_QUOTED}":
        ResourcePattern("gcs_bucket", "gcp",
                        ("storage.objects.get",),
                        name_group=1, sdk_label="google-cloud-storage"),
    rf"new\s+Storage\(.*\)\.bucket\(\s*{_QUOTED}":
        ResourcePattern("gcs_bucket", "gcp",
                        ("storage.objects.get",),
                        name_group=1, sdk_label="@google-cloud/storage"),

    # Pub/Sub
    rf"PublisherClient.*topic_path\(.*{_QUOTED}\s*\)":
        ResourcePattern("pubsub_topic", "gcp", ("pubsub.topics.publish",),
                        name_group=1, sdk_label="google-cloud-pubsub"),
    rf"\.publish\s*\(\s*topic_path":
        ResourcePattern("pubsub_topic", "gcp", ("pubsub.topics.publish",),
                        sdk_label="google-cloud-pubsub"),
    rf"SubscriberClient.*subscription_path\(.*{_QUOTED}\s*\)":
        ResourcePattern("pubsub_subscription", "gcp",
                        ("pubsub.subscriptions.consume",),
                        name_group=1, sdk_label="google-cloud-pubsub"),

    # Secret Manager
    rf"\.access_secret_version\s*\(":
        ResourcePattern("secret_manager_secret", "gcp",
                        ("secretmanager.versions.access",),
                        arg_keyword="name", sdk_label="google-cloud-secret-manager"),
    rf"projects/[^/]+/secrets/([A-Za-z0-9_\-]+)":
        ResourcePattern("secret_manager_secret", "gcp",
                        ("secretmanager.versions.access",),
                        name_group=1, sdk_label="google-cloud-secret-manager"),

    # Firestore
    rf"firestore\.Client\(\)\.collection\(\s*{_QUOTED}":
        ResourcePattern("firestore_collection", "gcp",
                        ("datastore.entities.get", "datastore.entities.create"),
                        name_group=1, sdk_label="google-cloud-firestore"),
}


# ── Terraform resource mapping ───────────────────────────────────────────────
# Maps (resource_kind, cloud_provider) → primary Terraform resource type.
# Used by the iac_generator to render the right HCL block when a
# `CloudResourceRef` of this kind needs to be provisioned.  Companion
# resources (versioning, encryption, public-access-block, …) live in the
# iac_generator's `_REQUIRED_STACK` keyed off the same kind.

RESOURCE_KIND_TO_TF: dict[tuple[str, str], str] = {
    # ── AWS ──
    ("s3_bucket",              "aws"): "aws_s3_bucket",
    ("sqs_queue",              "aws"): "aws_sqs_queue",
    ("sns_topic",              "aws"): "aws_sns_topic",
    ("eventbridge_rule",       "aws"): "aws_cloudwatch_event_rule",
    ("eventbridge_bus",        "aws"): "aws_cloudwatch_event_bus",
    ("dynamodb_table",         "aws"): "aws_dynamodb_table",
    ("ses_domain",             "aws"): "aws_ses_domain_identity",
    ("ses_identity",           "aws"): "aws_ses_email_identity",
    ("secrets_manager_secret", "aws"): "aws_secretsmanager_secret",
    ("ssm_parameter",          "aws"): "aws_ssm_parameter",
    ("kms_key",                "aws"): "aws_kms_key",
    ("ecr_repository",         "aws"): "aws_ecr_repository",
    # AWS — extended (Amplify Gen 2 / SAM / Serverless Framework targets)
    ("cognito_user_pool",        "aws"): "aws_cognito_user_pool",
    ("appsync_api",              "aws"): "aws_appsync_graphql_api",
    ("lambda_function",          "aws"): "aws_lambda_function",
    ("bedrock_model",            "aws"): "aws_bedrock_model_invocation_logging_configuration",
    ("pinpoint_app",             "aws"): "aws_pinpoint_app",
    ("rds_instance",             "aws"): "aws_db_instance",
    ("elasticache_cluster",      "aws"): "aws_elasticache_cluster",
    ("apigateway_rest_api",      "aws"): "aws_api_gateway_rest_api",
    ("apigateway_http_api",      "aws"): "aws_apigatewayv2_api",
    ("cloudfront_distribution",  "aws"): "aws_cloudfront_distribution",
    ("cloudwatch_log_group",     "aws"): "aws_cloudwatch_log_group",
    ("iam_role",                 "aws"): "aws_iam_role",
    # ── Azure ──
    ("blob_container",         "azure"): "azurerm_storage_container",
    ("servicebus_queue",       "azure"): "azurerm_servicebus_queue",
    ("servicebus_topic",       "azure"): "azurerm_servicebus_topic",
    ("eventgrid_topic",        "azure"): "azurerm_eventgrid_topic",
    ("key_vault_secret",       "azure"): "azurerm_key_vault_secret",
    ("cosmos_container",       "azure"): "azurerm_cosmosdb_sql_container",
    ("acr_repository",         "azure"): "azurerm_container_registry",
    # Azure — extended
    ("function_app",                "azure"): "azurerm_linux_function_app",
    ("cosmos_account",              "azure"): "azurerm_cosmosdb_account",
    ("cognitive_services_account",  "azure"): "azurerm_cognitive_account",
    ("event_hub_namespace",         "azure"): "azurerm_eventhub_namespace",
    ("app_configuration",           "azure"): "azurerm_app_configuration",
    ("managed_identity",            "azure"): "azurerm_user_assigned_identity",
    ("azure_sql_database",          "azure"): "azurerm_mssql_database",
    ("azure_redis_cache",           "azure"): "azurerm_redis_cache",
    ("app_service",                 "azure"): "azurerm_linux_web_app",
    ("storage_account",             "azure"): "azurerm_storage_account",
    ("application_insights",        "azure"): "azurerm_application_insights",
    # ── GCP ──
    ("gcs_bucket",             "gcp"): "google_storage_bucket",
    ("pubsub_topic",           "gcp"): "google_pubsub_topic",
    ("pubsub_subscription",    "gcp"): "google_pubsub_subscription",
    ("spanner_db",             "gcp"): "google_spanner_database",
    ("secret_manager_secret",  "gcp"): "google_secret_manager_secret",
    ("firestore_collection",   "gcp"): "google_firestore_database",  # collection is a path under one DB
    ("gar_repository",         "gcp"): "google_artifact_registry_repository",
    # GCP — extended
    ("cloud_run_service",      "gcp"): "google_cloud_run_v2_service",
    ("cloud_function",         "gcp"): "google_cloudfunctions2_function",
    ("bigquery_dataset",       "gcp"): "google_bigquery_dataset",
    ("vertex_ai_endpoint",     "gcp"): "google_vertex_ai_endpoint",
    ("cloud_sql_instance",     "gcp"): "google_sql_database_instance",
    ("firestore_database",     "gcp"): "google_firestore_database",
    ("memorystore_redis",      "gcp"): "google_redis_instance",
    # ── Provider-agnostic kinds ──────────────────────────────────────
    # Empty TF type — the iac_generator must pick a concrete (kind,
    # provider) before rendering.  Re-resolution happens after the
    # wizard's target_cloud is known (env-var connection-string parsing
    # may also lift `any` to a specific provider before that).
    ("sql_database",      "any"): "",
    ("nosql_database",    "any"): "",
    ("kv_cache",          "any"): "",
    ("search_engine",     "any"): "",
    ("object_store",      "any"): "",
    ("cdn",               "any"): "",
    # External-SaaS kinds — no Terraform resource (the SaaS lives
    # outside the user's cloud), but recorded so iac_generator can emit
    # the env-var/secret wiring and the IAM-equivalent (e.g. API key
    # rotation, webhook registration).
    ("ai_model_endpoint", "openai"):    "",
    ("ai_model_endpoint", "anthropic"): "",
    ("ai_model_endpoint", "cohere"):    "",
    ("ai_model_endpoint", "mistral"):   "",
    ("payment_provider",  "stripe"):    "",
    ("email_provider",    "sendgrid"):  "",
    ("email_provider",    "resend"):    "",
    ("email_provider",    "postmark"):  "",
    ("identity_provider", "auth0"):     "",
    ("identity_provider", "clerk"):     "",
    ("identity_provider", "oauth_generic"): "",
}


# ── Scanning ─────────────────────────────────────────────────────────────────
# Pre-compile every pattern once.  The catalog is fixed at import time so
# repeated scans don't pay the compilation cost.
_COMPILED: tuple[tuple[re.Pattern, ResourcePattern], ...] = tuple(
    (re.compile(pat), spec) for pat, spec in SDK_PATTERNS.items()
)


def _extract_arg(line: str, keyword: str) -> tuple[str, str]:
    """Pull a kwarg value out of a single line.  Returns (literal_name,
    env_var_name); both empty when nothing matches.

    Handles:
        Bucket="my-bucket"                      → ("my-bucket", "")
        Bucket=os.environ["BUCKET_NAME"]        → ("",          "BUCKET_NAME")
        Bucket=os.environ.get("BUCKET_NAME")    → ("",          "BUCKET_NAME")
        Bucket=process.env.BUCKET_NAME          → ("",          "BUCKET_NAME")
        Bucket=settings.BUCKET_NAME             → ("",          "BUCKET_NAME")
    """
    if not keyword:
        return "", ""
    # Literal form first.
    m = re.search(rf"\b{re.escape(keyword)}\s*[:=]\s*{_QUOTED}", line)
    if m:
        return m.group(1), ""
    # Env-var form.
    m = re.search(rf"\b{re.escape(keyword)}\s*[:=]\s*{_ENVVAR}", line)
    if m:
        return "", next((g for g in m.groups() if g), "")
    return "", ""


def scan(text: str, service_name: str, file: str) -> list[ScanHit]:
    """Scan a source text and return every SDK call site we recognise.

    Line-oriented: each line is matched against every compiled pattern.
    This is intentional — most real call sites fit on one line, and
    multi-line forms (broken-up kwargs, builder chains) are recovered
    later by the resolver via AST when warranted.  False positives are
    acceptable here because the resolver deduplicates hits before they
    become `CloudResourceRef` entries.
    """
    hits: list[ScanHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", "//", "/*", "*")):
            continue
        for regex, spec in _COMPILED:
            m = regex.search(line)
            if not m:
                continue
            name = ""
            envvar = ""
            if spec.name_group:
                try:
                    name = m.group(spec.name_group) or ""
                except IndexError:
                    name = ""
            if not name and spec.arg_keyword:
                name, envvar = _extract_arg(line, spec.arg_keyword)
            hits.append(ScanHit(
                kind=spec.kind,
                provider=spec.provider,
                iam_actions=spec.iam,
                resource_name=name,
                env_var_ref=envvar,
                file=file,
                line=lineno,
                snippet=line[:200],
                sdk_label=spec.sdk_label,
            ))
    return hits


# ── Convenience accessors ────────────────────────────────────────────────────

def terraform_resource_for(kind: str, provider: str) -> str:
    """Return the Terraform resource type for a CloudResourceRef.kind on the
    given cloud, or "" when the pair isn't registered yet."""
    return RESOURCE_KIND_TO_TF.get((kind, provider), "")


def known_kinds_for(provider: str) -> set[str]:
    """Every resource kind the catalog knows how to render for `provider`."""
    return {k for (k, p) in RESOURCE_KIND_TO_TF if p == provider}
