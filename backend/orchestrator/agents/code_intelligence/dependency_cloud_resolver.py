"""Module A — Manifest-driven cloud-resource detection.

Companion to `cloud_sdk_resolver` (which scans for SDK *call sites*).
This resolver reads the dependency *manifests* already extracted by the
code_intelligence agent (the `PipelineState.dependencies` map keyed by
package manager) and emits `ScanHit` entries for every cloud-related
package it recognises.

Why both call-site and manifest resolution?
-------------------------------------------
Call-site detection catches low-level SDK use like `s3.put_object(...)`
or `new PutObjectCommand({...})` — the classic boto3 / @aws-sdk style.
That misses every modern stack that wraps cloud resources behind a
declarative or higher-level client:

  * AWS Amplify Gen 2  — `client.models.Recipe.list()`
  * Vercel / Next.js   — `import { sql } from "@vercel/postgres"`
  * Prisma / Drizzle   — `prisma.user.create(...)`
  * Azure SDK clients  — `new BlobServiceClient(...)` (no kwarg pattern)
  * GCP client libs    — `new Storage().bucket(...)`

The dependency itself, however, *uniquely identifies the cloud service
in use*.  A repo with `@aws-amplify/backend-storage` is using S3, full
stop — no source scan required.

What is and isn't emitted
-------------------------
This resolver only knows `(kind, provider, iam_actions)` for each
dependency.  It does NOT know the resource's name (a bucket called
"recipe-images") — that comes from Module B (declarative IaC readers).
A `ScanHit` from here carries `resource_name=""` and `env_var_ref=""`;
the host-side resolver dedupes against Module B / call-site hits and
the iac_generator falls back to a generated name when none is provided.

Provider="any" semantics
------------------------
ORMs and ORM-adjacent packages (`prisma`, `mongoose`, `ioredis`, …)
don't reveal the cloud they target — that depends on a connection
string at deploy time.  These emit `provider="any"`; the agent's
`_finalise_provider_any` pass later lifts them to a concrete provider
when (a) an env-var connection string matches a known cloud hostname,
or (b) the wizard's target_cloud is the tie-breaker.

External-SaaS providers (Stripe, SendGrid, OpenAI, Anthropic, …)
use `provider=<saas_name>` directly — the iac_generator emits no
Terraform for these but wires the API-key env var + secret store entry.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from backend.orchestrator.agents.code_intelligence.iam_catalog import (
    ScanHit,
)
from backend.shared.schemas.pipeline_state import (
    ServiceInfo, _ALLOWED_RESOURCE_KINDS,
)


# ── Result type ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _DepSpec:
    """(kind, provider, iam_actions, sdk_label).  Frozen for set use."""
    kind:        str
    provider:    str
    iam:         tuple[str, ...]
    sdk_label:   str


# ── Pattern table ────────────────────────────────────────────────────────────
# Keyed by exact dependency name as it appears in the manifest.  Use
# `_prefix` entries below for fuzzy matches like "@aws-sdk/client-*".

DEP_TO_RESOURCE: dict[str, _DepSpec] = {
    # ── AWS — Amplify Gen 2 ──────────────────────────────────────────
    # Amplify packages are NOT mapped to resources by mere presence.
    # Module B (amplify_reader) is the AUTHORITATIVE source for what a
    # Gen 2 app provisions: it reads `amplify/{auth,data,storage}/
    # resource.ts` and emits only what's actually declared (defineAuth →
    # Cognito, defineData → AppSync + named tables, defineStorage → S3,
    # custom resolvers → their backing resource).
    #
    # Detecting from package presence is a false-positive machine here:
    # the `@aws-amplify/backend` CLI umbrella transitively depends on
    # backend-auth / backend-storage / backend-function / backend-secret
    # / ai-constructs REGARDLESS of what the app configures.  On
    # recipe-ai (an AppSync→Bedrock app with no auth/storage/secrets)
    # that produced phantom Cognito / S3 / Lambda / Secrets Manager.
    # Same class of bug we fixed for `@aws-sdk/client-*`.
    #
    # All Amplify packages therefore carry kind="" — acknowledged (so a
    # provider="any" sibling can still lift to "aws") but emitting no
    # resource.  Module B owns Amplify resource detection.
    "@aws-amplify/auth":             _DepSpec("", "aws", (), "amplify.auth"),
    "@aws-amplify/backend-auth":     _DepSpec("", "aws", (), "amplify.backend-auth"),
    "@aws-amplify/api":              _DepSpec("", "aws", (), "amplify.api"),
    "@aws-amplify/api-graphql":      _DepSpec("", "aws", (), "amplify.api-graphql"),
    "@aws-amplify/backend-data":     _DepSpec("", "aws", (), "amplify.backend-data"),
    "@aws-amplify/datastore":        _DepSpec("", "aws", (), "amplify.datastore"),
    "@aws-amplify/backend-storage":  _DepSpec("", "aws", (), "amplify.backend-storage"),
    "@aws-amplify/storage":          _DepSpec("", "aws", (), "amplify.storage"),
    "@aws-amplify/backend-function": _DepSpec("", "aws", (), "amplify.backend-function"),
    "@aws-amplify/backend-secret":   _DepSpec("", "aws", (), "amplify.backend-secret"),
    "@aws-amplify/ai-constructs":    _DepSpec("", "aws", (), "amplify.ai"),
    "@aws-amplify/notifications":    _DepSpec("", "aws", (), "amplify.notifications"),
    "@aws-amplify/analytics":        _DepSpec("", "aws", (), "amplify.analytics"),
    "aws-amplify":                   _DepSpec("", "aws", (), "amplify.umbrella"),
    "@aws-amplify/backend":          _DepSpec("", "aws", (), "amplify.backend"),
    "@aws-amplify/core":             _DepSpec("", "aws", (), "amplify.core"),

    # ── AWS — granular SDKs are NOT detected here ────────────────────
    # The granular `@aws-sdk/client-*` (v3), `aws-sdk` (v2) and `boto3`
    # packages are deliberately NOT mapped to resources by dependency
    # PRESENCE.  Reason: the AWS SDK is hyper-modular — `@aws-sdk/client-
    # rds`, `client-ssm`, `client-cloudwatch-logs` etc. routinely appear
    # as *transitive* deps of Amplify / other AWS packages even when the
    # app never touches those services.  Detecting on presence produced
    # phantom RDS / SSM / CloudWatch resources (observed on recipe-ai).
    # Accurate AWS-SDK detection is the CALL-SITE scanner's job (it sees
    # `new PutObjectCommand(...)` / `s3.put_object(...)` — actual usage).
    # We only record the umbrella packages with empty kind so they can
    # still lift a `provider="any"` sibling to "aws" without inventing a
    # resource.
    "aws-sdk":                       _DepSpec("",                        "aws", (), "aws-sdk.v2"),
    "boto3":                         _DepSpec("",                        "aws", (), "boto3"),
    "botocore":                      _DepSpec("",                        "aws", (), "botocore"),
    "serverless":                    _DepSpec("",                        "aws", (), "serverless.framework"),

    # ── Azure — JS/TS SDK ────────────────────────────────────────────
    "@azure/storage-blob":           _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/blobServices/containers/read", "Microsoft.Storage/storageAccounts/blobServices/containers/write"), "azure.storage-blob"),
    "@azure/storage-queue":          _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/queueServices/queues/messages/write",), "azure.storage-queue"),
    "@azure/storage-file-share":     _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/fileServices/shares/read",), "azure.storage-file"),
    "@azure/cosmos":                 _DepSpec("cosmos_account",          "azure", ("Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/read", "Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/write"), "azure.cosmos"),
    "@azure/keyvault-secrets":       _DepSpec("key_vault_secret",        "azure", ("Microsoft.KeyVault/vaults/secrets/getSecret/action", "Microsoft.KeyVault/vaults/secrets/setSecret/action"), "azure.keyvault-secrets"),
    "@azure/keyvault-keys":          _DepSpec("key_vault_secret",        "azure", ("Microsoft.KeyVault/vaults/keys/read",), "azure.keyvault-keys"),
    "@azure/service-bus":            _DepSpec("servicebus_queue",        "azure", ("Microsoft.ServiceBus/namespaces/queues/messages/send/action", "Microsoft.ServiceBus/namespaces/queues/messages/receive/action"), "azure.service-bus"),
    "@azure/event-hubs":             _DepSpec("event_hub_namespace",     "azure", ("Microsoft.EventHub/namespaces/eventhubs/messages/send/action",), "azure.event-hubs"),
    "@azure/event-grid":             _DepSpec("eventgrid_topic",         "azure", ("Microsoft.EventGrid/topics/events/send/action",), "azure.event-grid"),
    "@azure/identity":               _DepSpec("managed_identity",        "azure", ("Microsoft.ManagedIdentity/userAssignedIdentities/read",), "azure.identity"),
    "@azure/app-configuration":      _DepSpec("app_configuration",       "azure", ("Microsoft.AppConfiguration/configurationStores/keyValues/read",), "azure.app-configuration"),
    "@azure/openai":                 _DepSpec("cognitive_services_account","azure", ("Microsoft.CognitiveServices/accounts/OpenAI/deployments/chat/completions/action",), "azure.openai"),
    "@azure/ai-form-recognizer":     _DepSpec("cognitive_services_account","azure", ("Microsoft.CognitiveServices/accounts/FormRecognizer/analyze/action",), "azure.form-recognizer"),
    "@azure/ai-text-analytics":      _DepSpec("cognitive_services_account","azure", ("Microsoft.CognitiveServices/accounts/TextAnalytics/*/action",), "azure.text-analytics"),
    "@azure/communication-email":    _DepSpec("",                         "azure", ("Microsoft.Communication/CommunicationServices/Email/Messages/send/action",), "azure.communication-email"),
    "@azure/communication-sms":      _DepSpec("",                         "azure", ("Microsoft.Communication/CommunicationServices/SMS/Messages/send/action",), "azure.communication-sms"),
    "@azure/data-tables":            _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/tableServices/tables/entities/read",), "azure.data-tables"),

    # Azure — Python SDK ────────────────────────────────────────────
    "azure-storage-blob":            _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/blobServices/containers/read", "Microsoft.Storage/storageAccounts/blobServices/containers/write"), "azure.storage-blob.python"),
    "azure-storage-queue":           _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/queueServices/queues/messages/write",), "azure.storage-queue.python"),
    "azure-cosmos":                  _DepSpec("cosmos_account",          "azure", ("Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/read", "Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/write"), "azure.cosmos.python"),
    "azure-keyvault-secrets":        _DepSpec("key_vault_secret",        "azure", ("Microsoft.KeyVault/vaults/secrets/getSecret/action",), "azure.keyvault-secrets.python"),
    "azure-servicebus":              _DepSpec("servicebus_queue",        "azure", ("Microsoft.ServiceBus/namespaces/queues/messages/send/action",), "azure.servicebus.python"),
    "azure-eventhub":                _DepSpec("event_hub_namespace",     "azure", ("Microsoft.EventHub/namespaces/eventhubs/messages/send/action",), "azure.eventhub.python"),
    "azure-identity":                _DepSpec("managed_identity",        "azure", ("Microsoft.ManagedIdentity/userAssignedIdentities/read",), "azure.identity.python"),
    "azure-ai-formrecognizer":       _DepSpec("cognitive_services_account","azure", ("Microsoft.CognitiveServices/accounts/FormRecognizer/analyze/action",), "azure.form-recognizer.python"),
    "azure-ai-textanalytics":        _DepSpec("cognitive_services_account","azure", ("Microsoft.CognitiveServices/accounts/TextAnalytics/*/action",), "azure.text-analytics.python"),
    "azure-functions":               _DepSpec("function_app",            "azure", (), "azure.functions.python"),

    # ── GCP — JS/TS SDK ──────────────────────────────────────────────
    "@google-cloud/storage":         _DepSpec("gcs_bucket",              "gcp", ("storage.objects.get", "storage.objects.create", "storage.objects.delete", "storage.objects.list"), "gcp.storage"),
    "@google-cloud/firestore":       _DepSpec("firestore_database",      "gcp", ("datastore.entities.get", "datastore.entities.create", "datastore.entities.update", "datastore.entities.delete"), "gcp.firestore"),
    "@google-cloud/pubsub":          _DepSpec("pubsub_topic",            "gcp", ("pubsub.topics.publish", "pubsub.subscriptions.consume"), "gcp.pubsub"),
    "@google-cloud/bigquery":        _DepSpec("bigquery_dataset",        "gcp", ("bigquery.datasets.get", "bigquery.tables.getData", "bigquery.jobs.create"), "gcp.bigquery"),
    "@google-cloud/secret-manager":  _DepSpec("secret_manager_secret",   "gcp", ("secretmanager.versions.access",), "gcp.secret-manager"),
    "@google-cloud/aiplatform":      _DepSpec("vertex_ai_endpoint",      "gcp", ("aiplatform.endpoints.predict",), "gcp.aiplatform"),
    "@google-cloud/spanner":         _DepSpec("spanner_db",              "gcp", ("spanner.databases.read", "spanner.databases.write"), "gcp.spanner"),
    "@google-cloud/tasks":           _DepSpec("pubsub_topic",            "gcp", ("cloudtasks.tasks.create",), "gcp.cloudtasks"),
    "@google-cloud/translate":       _DepSpec("",                         "gcp", ("cloudtranslate.generalModels.predict",), "gcp.translate"),
    "@google-cloud/vision":          _DepSpec("",                         "gcp", ("vision.images.annotate",), "gcp.vision"),
    "@google-cloud/logging":         _DepSpec("",                         "gcp", ("logging.logEntries.create",), "gcp.logging"),
    "@google/generative-ai":         _DepSpec("vertex_ai_endpoint",      "gcp", ("generativelanguage.models.generateContent",), "gcp.generative-ai"),
    "firebase-admin":                _DepSpec("firestore_database",      "gcp", ("datastore.entities.get", "datastore.entities.create", "firebaseauth.users.get"), "gcp.firebase-admin"),
    "firebase":                      _DepSpec("firestore_database",      "gcp", ("datastore.entities.get",), "gcp.firebase-client"),

    # GCP — Python SDK ──────────────────────────────────────────────
    "google-cloud-storage":          _DepSpec("gcs_bucket",              "gcp", ("storage.objects.get", "storage.objects.create"), "gcp.storage.python"),
    "google-cloud-firestore":        _DepSpec("firestore_database",      "gcp", ("datastore.entities.get", "datastore.entities.create"), "gcp.firestore.python"),
    "google-cloud-pubsub":           _DepSpec("pubsub_topic",            "gcp", ("pubsub.topics.publish", "pubsub.subscriptions.consume"), "gcp.pubsub.python"),
    "google-cloud-bigquery":         _DepSpec("bigquery_dataset",        "gcp", ("bigquery.datasets.get", "bigquery.tables.getData"), "gcp.bigquery.python"),
    "google-cloud-secret-manager":   _DepSpec("secret_manager_secret",   "gcp", ("secretmanager.versions.access",), "gcp.secret-manager.python"),
    "google-cloud-aiplatform":       _DepSpec("vertex_ai_endpoint",      "gcp", ("aiplatform.endpoints.predict",), "gcp.aiplatform.python"),
    "google-generativeai":           _DepSpec("vertex_ai_endpoint",      "gcp", ("generativelanguage.models.generateContent",), "gcp.gemini.python"),

    # ── Provider-agnostic ORMs and data clients ──────────────────────
    # These emit provider="any"; the agent's post-pass lifts the provider
    # when env-var connection strings reveal a known cloud.
    "prisma":                        _DepSpec("sql_database",            "any", (), "prisma"),
    "@prisma/client":                _DepSpec("sql_database",            "any", (), "prisma.client"),
    "drizzle-orm":                   _DepSpec("sql_database",            "any", (), "drizzle"),
    "typeorm":                       _DepSpec("sql_database",            "any", (), "typeorm"),
    "sequelize":                     _DepSpec("sql_database",            "any", (), "sequelize"),
    "knex":                          _DepSpec("sql_database",            "any", (), "knex"),
    "kysely":                        _DepSpec("sql_database",            "any", (), "kysely"),
    "pg":                            _DepSpec("sql_database",            "any", (), "node-postgres"),
    "postgres":                      _DepSpec("sql_database",            "any", (), "postgres.js"),
    "mysql2":                        _DepSpec("sql_database",            "any", (), "mysql2"),
    "mysql":                         _DepSpec("sql_database",            "any", (), "mysql"),
    "mssql":                         _DepSpec("sql_database",            "any", (), "mssql"),
    "sqlite3":                       _DepSpec("sql_database",            "any", (), "sqlite3"),
    "better-sqlite3":                _DepSpec("sql_database",            "any", (), "better-sqlite3"),
    # Document stores
    "mongoose":                      _DepSpec("nosql_database",          "any", (), "mongoose"),
    "mongodb":                       _DepSpec("nosql_database",          "any", (), "mongodb"),
    # K/V caches and queue libs that use Redis
    "ioredis":                       _DepSpec("kv_cache",                "any", (), "ioredis"),
    "redis":                         _DepSpec("kv_cache",                "any", (), "redis"),
    "bullmq":                        _DepSpec("kv_cache",                "any", (), "bullmq"),
    "bull":                          _DepSpec("kv_cache",                "any", (), "bull"),
    # Search
    "@elastic/elasticsearch":        _DepSpec("search_engine",           "any", (), "elasticsearch"),
    "meilisearch":                   _DepSpec("search_engine",           "any", (), "meilisearch"),
    "algoliasearch":                 _DepSpec("search_engine",           "algolia", (), "algolia"),
    "typesense":                     _DepSpec("search_engine",           "any", (), "typesense"),

    # Vercel-platform data products (managed cloud-agnostic on the surface
    # but each maps to a specific provider under the hood — Neon for
    # Postgres, Upstash for KV, etc.  Use `vercel_*` provider tag so the
    # iac_generator can emit the connection wiring without trying to
    # provision the backing service.)
    "@vercel/postgres":              _DepSpec("sql_database",            "vercel", (), "vercel.postgres"),
    "@vercel/kv":                    _DepSpec("kv_cache",                "vercel", (), "vercel.kv"),
    "@vercel/blob":                  _DepSpec("object_store",            "vercel", (), "vercel.blob"),
    "@neondatabase/serverless":      _DepSpec("sql_database",            "neon",   (), "neon.serverless"),
    "@planetscale/database":         _DepSpec("sql_database",            "planetscale", (), "planetscale"),
    "@upstash/redis":                _DepSpec("kv_cache",                "upstash", (), "upstash.redis"),
    "@upstash/kafka":                _DepSpec("event_hub_namespace",     "upstash", (), "upstash.kafka"),

    # ── External SaaS (provider = SaaS name, no Terraform resource) ──
    "openai":                        _DepSpec("ai_model_endpoint",       "openai", (), "openai"),
    "@anthropic-ai/sdk":             _DepSpec("ai_model_endpoint",       "anthropic", (), "anthropic"),
    "cohere-ai":                     _DepSpec("ai_model_endpoint",       "cohere", (), "cohere"),
    "@mistralai/mistralai":          _DepSpec("ai_model_endpoint",       "mistral", (), "mistral"),
    # Python equivalents
    "anthropic":                     _DepSpec("ai_model_endpoint",       "anthropic", (), "anthropic.python"),
    # Payments
    "stripe":                        _DepSpec("payment_provider",        "stripe", (), "stripe"),
    "@stripe/stripe-js":             _DepSpec("payment_provider",        "stripe", (), "stripe.js"),
    # Email
    "@sendgrid/mail":                _DepSpec("email_provider",          "sendgrid", (), "sendgrid"),
    "sendgrid":                      _DepSpec("email_provider",          "sendgrid", (), "sendgrid.python"),
    "resend":                        _DepSpec("email_provider",          "resend", (), "resend"),
    "postmark":                      _DepSpec("email_provider",          "postmark", (), "postmark"),
    "nodemailer":                    _DepSpec("email_provider",          "smtp_generic", (), "nodemailer"),
    # Auth SaaS
    "next-auth":                     _DepSpec("identity_provider",       "oauth_generic", (), "next-auth"),
    "@auth/core":                    _DepSpec("identity_provider",       "oauth_generic", (), "auth.js"),
    "@clerk/nextjs":                 _DepSpec("identity_provider",       "clerk", (), "clerk.next"),
    "@clerk/clerk-react":            _DepSpec("identity_provider",       "clerk", (), "clerk.react"),
    "@auth0/nextjs-auth0":           _DepSpec("identity_provider",       "auth0", (), "auth0.next"),
    "@auth0/auth0-react":            _DepSpec("identity_provider",       "auth0", (), "auth0.react"),
    "@auth0/auth0-spa-js":           _DepSpec("identity_provider",       "auth0", (), "auth0.spa"),
}


# Prefix patterns — pick up `@aws-sdk/client-<service>` and similar
# generated families without enumerating every member.  Entries are
# applied in declared order; the first matching prefix wins.
# Each entry: (prefix, _DepSpec).  Kind is "" when the prefix is purely
# a family flag (real resource emitted by the call-site resolver against
# the imported command), populated when the package name itself is
# definitive.

_PREFIX_TABLE: tuple[tuple[str, _DepSpec], ...] = (
    # ── AWS SDK v3 — granular clients are NOT resource-mapped here ────
    # See the long comment in DEP_TO_RESOURCE: `@aws-sdk/client-*`
    # packages appear transitively far more often than they're used, so
    # detecting resources from their PRESENCE produces false positives
    # (phantom RDS/SSM/CloudWatch on recipe-ai).  The call-site scanner
    # detects real `@aws-sdk` usage by command-object instantiation.
    # The family fallback below still records "AWS is in play" (kind="")
    # so a sibling `provider="any"` resource can be lifted to "aws"
    # without an invented resource.
    ("@aws-sdk/",                           _DepSpec("",                       "aws", (), "aws-sdk")),

    # ── Azure — community / extended scopes ──────────────────────────
    ("@azure/storage-",                     _DepSpec("storage_account",         "azure", ("Microsoft.Storage/storageAccounts/blobServices/containers/read",), "azure.storage")),
    ("@azure/cognitiveservices-",           _DepSpec("cognitive_services_account","azure", ("Microsoft.CognitiveServices/accounts/*/action",), "azure.cognitive-services")),
    ("@azure/communication-",               _DepSpec("",                         "azure", (), "azure.communication")),
    ("@azure/",                             _DepSpec("",                         "azure", (), "azure.sdk")),

    # ── GCP — community / extended scopes ────────────────────────────
    ("@google-cloud/",                      _DepSpec("",                         "gcp", (), "gcp.sdk")),
    ("google-cloud-",                       _DepSpec("",                         "gcp", (), "gcp.sdk.python")),
)


# ── Public API ───────────────────────────────────────────────────────────────

def _lookup(dep_name: str) -> _DepSpec | None:
    """Look up an exact match first, then fall through to prefix table.
    Returns None if no match — caller skips.
    """
    spec = DEP_TO_RESOURCE.get(dep_name)
    if spec is not None:
        return spec
    for prefix, spec in _PREFIX_TABLE:
        if dep_name.startswith(prefix):
            return spec
    return None


def _iter_deps(dependencies: dict[str, Any]) -> Iterable[tuple[str, str, str]]:
    """Yield (package_manager, dep_name, version) over every dep across
    every package manager.  Tolerates the two shapes seen in the wild:

        flat:    {"node": {"foo": "1.0", "bar": "2.0"}}
        legacy:  {"foo": "1.0"}            (treated as language-agnostic)

    Manifests-per-language are walked in a stable order so emitted hits
    sort deterministically.
    """
    if not isinstance(dependencies, dict) or not dependencies:
        return
    # Detect "legacy flat" shape: all values are str/None.  In that case
    # we treat the dict as one manager (unknown — empty string).
    if all(isinstance(v, (str, type(None))) for v in dependencies.values()):
        for name, ver in sorted(dependencies.items()):
            if isinstance(name, str) and name:
                yield "", name, ver or ""
        return
    # Nested shape — outer key is the manager (node / python / go / java).
    for mgr in sorted(dependencies.keys()):
        sub = dependencies.get(mgr)
        if not isinstance(sub, dict):
            continue
        for name, ver in sorted(sub.items()):
            if isinstance(name, str) and name:
                yield str(mgr), name, str(ver or "")


def resolve_dependencies(
    dependencies: dict[str, Any],
    services: list[ServiceInfo],
    *,
    hit_to_service: Callable[[str], str] | None = None,
) -> list[ScanHit]:
    """Emit one `ScanHit` per recognised dependency.

    `dependencies` is `PipelineState.dependencies` (or `ArchitectureReport
    .dependencies`).  `services` is used only to attach the hit to a
    plausible owning service (the closest one to the manifest file).
    The `file=` and `line=` fields are best-effort: when we can't trace
    a dep to a specific package.json / requirements.txt, we fall back
    to the service's path with line 0.

    `hit_to_service` lets the caller override the owner-attribution; the
    default looks for a service whose `path` matches a probable manifest
    location (`<svc.path>/package.json`, `<svc.path>/requirements.txt`).

    Important: dedup happens DOWNSTREAM in `cloud_sdk_resolver.resolve`.
    This function may emit duplicates (e.g. both `prisma` and `@prisma/
    client`) — they collapse to one `CloudResourceRef` by `_dedup_key`.
    """
    hits: list[ScanHit] = []
    if not dependencies:
        return hits

    # Build a quick attribution helper.  Services with empty path are the
    # repo root fallback — every dep falls onto them when no specific
    # match is found.  Real per-manifest owner attribution is impossible
    # from the dep list alone (we don't know which package.json a given
    # entry came from); the caller can override via `hit_to_service`.
    fallback_owner = ""
    for svc in services:
        if not svc.path or svc.path in (".", "/"):
            fallback_owner = svc.name
            break
    if not fallback_owner and services:
        fallback_owner = services[0].name

    for mgr, name, _ver in _iter_deps(dependencies):
        spec = _lookup(name)
        if spec is None:
            continue
        # Empty `kind` = recognised SDK family but no specific resource
        # implied.  Skip — the call-site scanner will produce the real
        # hit, this dep just acknowledges the SDK was installed.
        if not spec.kind:
            continue
        if spec.kind not in _ALLOWED_RESOURCE_KINDS:
            # Schema vocabulary safeguard — keep in sync with
            # _ALLOWED_RESOURCE_KINDS additions in pipeline_state.py.
            continue
        owner = hit_to_service(name) if hit_to_service else fallback_owner
        # Best-effort file path: services usually have a manifest at
        # `<path>/package.json` or `<path>/requirements.txt`.  We don't
        # need it to exist — the iac_generator only uses it for tracing.
        manifest_file = ""
        if mgr == "node":
            manifest_file = "package.json"
        elif mgr == "python":
            manifest_file = "requirements.txt"
        elif mgr == "go":
            manifest_file = "go.mod"
        elif mgr == "java":
            manifest_file = "pom.xml"
        elif mgr == "ruby":
            manifest_file = "Gemfile"

        hits.append(ScanHit(
            kind=spec.kind,
            provider=spec.provider,
            iam_actions=spec.iam,
            resource_name="",      # Module A never knows the name
            env_var_ref="",
            file=manifest_file,
            line=0,
            snippet=f"{name}@{_ver}" if _ver else name,
            sdk_label=spec.sdk_label,
            detection_source="dependency",
        ))

    return hits


def known_dep_count() -> int:
    """Used by tests to guard against accidental shrink of the table."""
    return len(DEP_TO_RESOURCE) + len(_PREFIX_TABLE)
