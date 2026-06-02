"""Module B reader — Serverless Framework (`serverless.yml`).

Serverless Framework is genuinely cloud-agnostic: the `provider.name`
key selects the target (`aws` | `azure` | `google`) and the rest of the
config is shaped accordingly.  We parse the YAML directly — Serverless
configs are usually short enough that a single yaml.safe_load suffices.
When the YAML contains `${env:X}` / `${self:custom.Y}` placeholders
(common at the top of real configs) we strip them with regex so PyYAML
doesn't choke.

What we extract
---------------
* `functions:` block         → one `function_runtime` resource per fn
                                (lambda_function on AWS, function_app on
                                Azure, cloud_function on GCP).
* `resources.Resources:`     → CloudFormation-style AWS resources
                                inlined in the same file (S3, DynamoDB,
                                SQS, SNS, secrets, parameters).
* `provider.iam.role.statements` → cross-resource IAM grants attached to
                                   every function in the service.
* `provider.environment:`    → env vars (used by other resolvers; we
                                surface them for fusion).

What we DON'T extract
---------------------
* Custom CloudFormation includes (`resources.extensions.${file}.yml`)
* CDK constructs imported via `serverless-cdk-*` plugins
* Per-event-source resources (those become `lambda_function` properties
  rather than independent resources — keeps the model simple).
"""
from __future__ import annotations
import re
from typing import Any

from backend.orchestrator.agents.code_intelligence.declarative_iac_common import (
    DeclaredResource, FileProvider, first_existing,
)


_CANDIDATES = (
    "serverless.yml", "serverless.yaml",
    "serverless.ts", "serverless.js",      # rare TS/JS configs
)


def detect(file_provider: FileProvider) -> bool:
    return first_existing(file_provider, list(_CANDIDATES)) is not None


# ── YAML loading with placeholder tolerance ──────────────────────────────────

_PLACEHOLDER = re.compile(r"""\$\{[^}]+\}""")


def _safe_load(content: str) -> dict[str, Any]:
    """Strip `${...}` placeholders (replace with empty quoted strings)
    then yaml.safe_load.  Anything that still fails to parse returns {}
    — we never want this resolver to crash the pipeline.
    """
    try:
        import yaml  # type: ignore
    except ImportError:
        return {}
    sanitised = _PLACEHOLDER.sub('""', content)
    try:
        doc = yaml.safe_load(sanitised)
    except Exception:
        return {}
    return doc if isinstance(doc, dict) else {}


# ── Provider-specific kind mapping ───────────────────────────────────────────

_PROVIDER_FUNCTION_KIND: dict[str, tuple[str, str]] = {
    # provider.name → (kind, provider tag for our schema)
    "aws":        ("lambda_function", "aws"),
    "azure":      ("function_app",    "azure"),
    "google":     ("cloud_function",  "gcp"),
    "gcp":        ("cloud_function",  "gcp"),
}


# CloudFormation `Type` strings (under provider=aws) we map to our kinds.
_CFN_TYPE_TO_KIND: dict[str, tuple[str, tuple[str, ...]]] = {
    "AWS::S3::Bucket":                ("s3_bucket",              ("s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket")),
    "AWS::SQS::Queue":                ("sqs_queue",              ("sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage")),
    "AWS::SNS::Topic":                ("sns_topic",              ("sns:Publish",)),
    "AWS::DynamoDB::Table":           ("dynamodb_table",         ("dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem", "dynamodb:DeleteItem")),
    "AWS::SecretsManager::Secret":    ("secrets_manager_secret", ("secretsmanager:GetSecretValue",)),
    "AWS::SSM::Parameter":            ("ssm_parameter",          ("ssm:GetParameter",)),
    "AWS::KMS::Key":                  ("kms_key",                ("kms:Encrypt", "kms:Decrypt")),
    "AWS::Events::Rule":              ("eventbridge_rule",       ("events:PutEvents",)),
    "AWS::Events::EventBus":          ("eventbridge_bus",        ("events:PutEvents",)),
    "AWS::Cognito::UserPool":         ("cognito_user_pool",      ("cognito-idp:AdminCreateUser",)),
    "AWS::AppSync::GraphQLApi":       ("appsync_api",            ("appsync:GraphQL",)),
    "AWS::ApiGateway::RestApi":       ("apigateway_rest_api",    ()),
    "AWS::ApiGatewayV2::Api":         ("apigateway_http_api",    ()),
    "AWS::CloudFront::Distribution":  ("cloudfront_distribution",()),
    "AWS::Logs::LogGroup":            ("cloudwatch_log_group",   ("logs:PutLogEvents",)),
    "AWS::Lambda::Function":          ("lambda_function",        ("lambda:InvokeFunction",)),
    "AWS::IAM::Role":                 ("iam_role",               ()),
}


# ── Parsers ──────────────────────────────────────────────────────────────────

def _parse_functions(file_path: str, doc: dict, provider_name: str) -> list[DeclaredResource]:
    fns = doc.get("functions") or {}
    if not isinstance(fns, dict):
        return []
    kind_provider = _PROVIDER_FUNCTION_KIND.get(provider_name)
    if not kind_provider:
        # Unknown provider — record nothing rather than guess; the
        # call-site scanner and Module A still get a shot.
        return []
    kind, provider = kind_provider
    iam = ("lambda:InvokeFunction",) if provider == "aws" else ()
    out: list[DeclaredResource] = []
    for fn_name, cfg in fns.items():
        if not isinstance(cfg, dict):
            cfg = {}
        handler = cfg.get("handler") or ""
        runtime = doc.get("provider", {}).get("runtime") or cfg.get("runtime") or ""
        memory = cfg.get("memorySize") or doc.get("provider", {}).get("memorySize") or ""
        timeout = cfg.get("timeout") or doc.get("provider", {}).get("timeout") or ""
        events = cfg.get("events") or []
        event_kinds = sorted({
            list(e.keys())[0] for e in events
            if isinstance(e, dict) and e
        })
        props: dict = {}
        if handler: props["handler"] = str(handler)
        if runtime: props["runtime"] = str(runtime)
        if memory:  props["memory_mb"] = str(memory)
        if timeout: props["timeout_s"] = str(timeout)
        if event_kinds: props["event_sources"] = ",".join(event_kinds)
        out.append(DeclaredResource(
            kind=kind, provider=provider,
            resource_name=str(fn_name),
            iam_actions=iam,
            file=file_path,
            snippet=f"functions.{fn_name}",
            sdk_label="serverless.function",
            properties=props,
        ))
    return out


def _parse_resources_aws(file_path: str, doc: dict) -> list[DeclaredResource]:
    """Inline CloudFormation under `resources.Resources` (AWS only)."""
    rsc = ((doc.get("resources") or {}).get("Resources") or {})
    if not isinstance(rsc, dict):
        return []
    out: list[DeclaredResource] = []
    for logical_id, body in rsc.items():
        if not isinstance(body, dict):
            continue
        cfn_type = body.get("Type") or ""
        mapped = _CFN_TYPE_TO_KIND.get(cfn_type)
        if not mapped:
            continue
        kind, iam = mapped
        props_doc = body.get("Properties") or {}
        # Pull the explicit physical name when present; otherwise leave
        # empty and let the iac_generator derive from logical_id.
        physical_name = ""
        for key in ("BucketName", "QueueName", "TopicName", "TableName",
                    "Name", "FunctionName", "DistributionConfig",
                    "RestApiName"):
            if isinstance(props_doc.get(key), str):
                physical_name = props_doc[key]
                break
        properties: dict = {"logical_id": logical_id}
        for k, v in props_doc.items():
            if isinstance(v, (str, int, float, bool)):
                properties[k] = str(v)
        out.append(DeclaredResource(
            kind=kind,
            provider="aws",
            resource_name=physical_name or logical_id,
            iam_actions=iam,
            file=file_path,
            snippet=f"{logical_id}: {cfn_type}",
            sdk_label="serverless.cfn",
            properties=properties,
        ))
    return out


def _parse_provider_iam(file_path: str, doc: dict) -> tuple[str, ...]:
    """Pull every `Action:` string from `provider.iam.role.statements`.
    These IAM grants attach to every function in the service, so we
    return them so the caller can merge into each function resource's
    `iam_actions`.
    """
    prov = doc.get("provider") or {}
    if not isinstance(prov, dict):
        return ()
    iam = prov.get("iam")
    statements: list = []
    if isinstance(iam, dict):
        statements = ((iam.get("role") or {}).get("statements") or [])
        if not statements:
            statements = iam.get("statements") or []
    elif isinstance(iam, list):
        statements = iam
    if not isinstance(statements, list):
        return ()
    actions: list[str] = []
    for s in statements:
        if not isinstance(s, dict):
            continue
        a = s.get("Action")
        if isinstance(a, str):
            actions.append(a)
        elif isinstance(a, list):
            actions.extend(x for x in a if isinstance(x, str))
    # Deterministic, deduplicated.
    return tuple(sorted(set(actions)))


# ── Entry point ──────────────────────────────────────────────────────────────

def read(file_provider: FileProvider) -> list[DeclaredResource]:
    """Locate the Serverless config and emit every declared resource."""
    located = first_existing(file_provider, list(_CANDIDATES))
    if located is None:
        return []
    file_path, content = located
    # TS/JS configs are not safe to YAML-load — Serverless Framework
    # `serverless.ts` is a real TypeScript file.  We acknowledge it but
    # don't try to evaluate; the caller's dependency_cloud_resolver +
    # call-site scanner cover most of the surface anyway.
    if file_path.endswith((".ts", ".js")):
        return []
    doc = _safe_load(content)
    if not doc:
        return []
    provider_name = str((doc.get("provider") or {}).get("name") or "aws").lower()
    out: list[DeclaredResource] = []
    out.extend(_parse_functions(file_path, doc, provider_name))
    if provider_name == "aws":
        out.extend(_parse_resources_aws(file_path, doc))
    # Merge provider-level IAM into every function resource we emitted.
    extra_iam = _parse_provider_iam(file_path, doc)
    if extra_iam:
        for r in out:
            if r.sdk_label == "serverless.function":
                r.iam_actions = tuple(sorted(set(r.iam_actions) | set(extra_iam)))
    return out
