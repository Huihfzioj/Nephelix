"""Module B reader — AWS Serverless Application Model (SAM).

SAM templates are CloudFormation YAML with a `Transform: AWS::Serverless-
2016-10-31` directive and a small set of `AWS::Serverless::*` resource
types that expand into the underlying CloudFormation primitives at
deploy time.

We treat the `AWS::Serverless::*` family as first-class (they're how the
user thinks about the app) AND walk the rest of `Resources:` for raw
`AWS::*` types (lots of SAM apps mix both).

Differs from `serverless_reader` because:
  * SAM is AWS-only — no provider switch.
  * The file is a CloudFormation template with `Transform`, so we detect
    on either `Transform: AWS::Serverless-*` OR the presence of any
    `AWS::Serverless::*` type — both forms are seen in the wild.
  * SAM lets you declare APIs (`AWS::Serverless::Api`,
    `AWS::Serverless::HttpApi`), state machines, layers — extra kinds
    that don't appear in Serverless Framework configs.

We deliberately don't parse `Events:` blocks into separate resources —
they're function properties, not standalone cloud objects.
"""
from __future__ import annotations
import re
from typing import Any

from backend.orchestrator.agents.code_intelligence.declarative_iac_common import (
    DeclaredResource, FileProvider, first_existing,
)


_CANDIDATES = (
    "template.yaml", "template.yml",
    "sam-template.yaml", "sam-template.yml",
    "samconfig.yaml",  # config file — not a template, but signals SAM
)


def detect(file_provider: FileProvider) -> bool:
    """SAM-positive when a CFN template carries the Serverless transform
    OR uses any AWS::Serverless::* type.  We probe content because plain
    CFN templates also live at `template.yaml`."""
    for c in _CANDIDATES:
        text = file_provider(c)
        if not text:
            continue
        if "AWS::Serverless-" in text or "AWS::Serverless::" in text:
            return True
    return False


_PLACEHOLDER = re.compile(r"""\!(?:Ref|Sub|GetAtt|Join|ImportValue|FindInMap)\b[^\n]*""")
# CloudFormation intrinsic-function shorthands (`!Ref`, `!Sub`, …) are
# not standard YAML.  Strip them to "" so safe_load doesn't fail; we
# only care about Type names and physical-name strings, neither of which
# uses these intrinsics.


def _safe_load(content: str) -> dict[str, Any]:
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


# SAM-specific types come first; the CFN catalogue below picks up the
# rest.  Maps to (kind, iam_actions, sdk_label suffix).
_SAM_TYPE_TO_KIND: dict[str, tuple[str, tuple[str, ...], str]] = {
    "AWS::Serverless::Function":     ("lambda_function",        ("lambda:InvokeFunction",), "function"),
    "AWS::Serverless::Api":          ("apigateway_rest_api",    (), "api"),
    "AWS::Serverless::HttpApi":      ("apigateway_http_api",    (), "httpapi"),
    "AWS::Serverless::SimpleTable":  ("dynamodb_table",         ("dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:Scan"), "table"),
    "AWS::Serverless::StateMachine": ("lambda_function",        ("states:StartExecution",), "statemachine"),
    "AWS::Serverless::LayerVersion": ("",                        (), "layer"),    # not a standalone resource we model
}

_CFN_TYPE_TO_KIND: dict[str, tuple[str, tuple[str, ...]]] = {
    "AWS::S3::Bucket":                 ("s3_bucket",              ("s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket")),
    "AWS::SQS::Queue":                 ("sqs_queue",              ("sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage")),
    "AWS::SNS::Topic":                 ("sns_topic",              ("sns:Publish",)),
    "AWS::DynamoDB::Table":            ("dynamodb_table",         ("dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem", "dynamodb:DeleteItem")),
    "AWS::SecretsManager::Secret":     ("secrets_manager_secret", ("secretsmanager:GetSecretValue",)),
    "AWS::SSM::Parameter":             ("ssm_parameter",          ("ssm:GetParameter",)),
    "AWS::KMS::Key":                   ("kms_key",                ("kms:Encrypt", "kms:Decrypt")),
    "AWS::Events::Rule":               ("eventbridge_rule",       ("events:PutEvents",)),
    "AWS::Events::EventBus":           ("eventbridge_bus",        ("events:PutEvents",)),
    "AWS::Cognito::UserPool":          ("cognito_user_pool",      ("cognito-idp:AdminCreateUser",)),
    "AWS::AppSync::GraphQLApi":        ("appsync_api",            ("appsync:GraphQL",)),
    "AWS::ApiGateway::RestApi":        ("apigateway_rest_api",    ()),
    "AWS::ApiGatewayV2::Api":          ("apigateway_http_api",    ()),
    "AWS::CloudFront::Distribution":   ("cloudfront_distribution",()),
    "AWS::Logs::LogGroup":             ("cloudwatch_log_group",   ("logs:PutLogEvents",)),
    "AWS::Lambda::Function":           ("lambda_function",        ("lambda:InvokeFunction",)),
    "AWS::IAM::Role":                  ("iam_role",               ()),
    "AWS::RDS::DBInstance":            ("rds_instance",           ()),
    "AWS::ElastiCache::CacheCluster":  ("elasticache_cluster",    ()),
    "AWS::ElastiCache::ReplicationGroup": ("elasticache_cluster", ()),
}


def _physical_name_from_props(props: dict) -> str:
    """Lift the explicit physical name out of a CFN/SAM properties dict."""
    if not isinstance(props, dict):
        return ""
    for key in ("BucketName", "QueueName", "TopicName", "TableName",
                "FunctionName", "Name", "RestApiName", "DomainName",
                "ApiName", "StateMachineName"):
        v = props.get(key)
        if isinstance(v, str) and v:
            return v
    return ""


def _scalar_props(props: dict) -> dict[str, str]:
    """Flatten scalar properties for the report.  Skips dicts/lists —
    iac_generator pulls those itself when needed."""
    out: dict[str, str] = {}
    if not isinstance(props, dict):
        return out
    for k, v in props.items():
        if isinstance(v, (str, int, float, bool)):
            out[k] = str(v)
    return out


def read(file_provider: FileProvider) -> list[DeclaredResource]:
    located = first_existing(file_provider, list(_CANDIDATES))
    if located is None:
        return []
    file_path, content = located
    # If it's the samconfig.yaml (a deploy-config file, not a template),
    # detect signals SAM but we have no resources to extract here —
    # leave the real template parsing for the actual `template.yaml`.
    if file_path.endswith("samconfig.yaml"):
        # Try to find the real template alongside.
        for tmpl in ("template.yaml", "template.yml"):
            c = file_provider(tmpl)
            if c:
                file_path, content = tmpl, c
                break
        else:
            return []
    doc = _safe_load(content)
    if not doc:
        return []
    resources = doc.get("Resources") or {}
    if not isinstance(resources, dict):
        return []
    globals_doc = doc.get("Globals") or {}
    global_fn = globals_doc.get("Function") if isinstance(globals_doc, dict) else {}
    if not isinstance(global_fn, dict):
        global_fn = {}
    out: list[DeclaredResource] = []
    for logical_id, body in resources.items():
        if not isinstance(body, dict):
            continue
        cfn_type = body.get("Type") or ""
        props = body.get("Properties") or {}
        # Try SAM table first, fall through to plain CFN.
        sam_entry = _SAM_TYPE_TO_KIND.get(cfn_type)
        if sam_entry:
            kind, iam, label_suffix = sam_entry
            if not kind:
                continue
            properties = _scalar_props(props)
            properties["logical_id"] = logical_id
            # Merge globals for AWS::Serverless::Function — Runtime,
            # Handler, MemorySize, Timeout, Tracing, Layers are all
            # commonly only at Globals level.
            if cfn_type == "AWS::Serverless::Function":
                for k, v in global_fn.items():
                    if isinstance(v, (str, int, float, bool)) and k not in properties:
                        properties[k] = str(v)
            out.append(DeclaredResource(
                kind=kind, provider="aws",
                resource_name=_physical_name_from_props(props) or logical_id,
                iam_actions=iam,
                file=file_path,
                snippet=f"{logical_id}: {cfn_type}",
                sdk_label=f"sam.{label_suffix}",
                properties=properties,
            ))
            continue
        cfn_entry = _CFN_TYPE_TO_KIND.get(cfn_type)
        if cfn_entry:
            kind, iam = cfn_entry
            properties = _scalar_props(props)
            properties["logical_id"] = logical_id
            out.append(DeclaredResource(
                kind=kind, provider="aws",
                resource_name=_physical_name_from_props(props) or logical_id,
                iam_actions=iam,
                file=file_path,
                snippet=f"{logical_id}: {cfn_type}",
                sdk_label="sam.cfn",
                properties=properties,
            ))
    return out
