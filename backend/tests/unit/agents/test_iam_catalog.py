"""Unit tests for the cloud-SDK → resource/IAM catalog.

These tests pin down the call-site patterns the cloud_sdk_resolver
(Phase 2 / Track A) will rely on.  Each test exercises a realistic call
shape — literal name, env-var name, and a non-matching control — for
one SDK family.  Adding a new SDK to `SDK_PATTERNS` should come with a
test here.
"""
from backend.orchestrator.agents.code_intelligence.iam_catalog import (
    SDK_PATTERNS, RESOURCE_KIND_TO_TF,
    scan, terraform_resource_for, known_kinds_for,
)


# ── Sanity: every cataloged resource has a Terraform mapping ────────────────

def test_every_pattern_kind_has_terraform_mapping():
    pattern_kinds = {(spec.kind, spec.provider) for spec in SDK_PATTERNS.values()}
    missing = pattern_kinds - set(RESOURCE_KIND_TO_TF)
    assert not missing, f"patterns without TF mapping: {sorted(missing)}"


def test_terraform_resource_for_known_pair_returns_tf_type():
    assert terraform_resource_for("s3_bucket", "aws") == "aws_s3_bucket"
    assert terraform_resource_for("blob_container", "azure") == "azurerm_storage_container"
    assert terraform_resource_for("gcs_bucket", "gcp") == "google_storage_bucket"


def test_terraform_resource_for_unknown_pair_returns_empty():
    assert terraform_resource_for("s3_bucket", "azure") == ""
    assert terraform_resource_for("nonexistent_kind", "aws") == ""


def test_known_kinds_for_returns_provider_set():
    aws = known_kinds_for("aws")
    assert "s3_bucket" in aws
    assert "sqs_queue" in aws
    assert "gcs_bucket" not in aws


# ── boto3 / Python ──────────────────────────────────────────────────────────

def test_scan_boto3_s3_put_with_literal_bucket():
    src = '''
    import boto3
    s3 = boto3.client("s3")
    s3.put_object(Bucket="user-uploads", Key=k, Body=data)
    '''
    hits = scan(src, service_name="api", file="api/handlers.py")
    s3_hits = [h for h in hits if h.kind == "s3_bucket"]
    assert s3_hits, "expected at least one s3_bucket hit"
    h = s3_hits[0]
    assert h.resource_name == "user-uploads"
    assert h.env_var_ref == ""
    assert "s3:PutObject" in h.iam_actions
    assert h.file == "api/handlers.py"
    assert h.line > 0


def test_scan_boto3_s3_get_with_env_var_bucket():
    src = '''
    import os, boto3
    s3 = boto3.client("s3")
    s3.get_object(Bucket=os.environ["MEDIA_BUCKET"], Key=k)
    '''
    hits = scan(src, service_name="api", file="api/handlers.py")
    hit = next(h for h in hits if h.kind == "s3_bucket")
    assert hit.resource_name == ""
    assert hit.env_var_ref == "MEDIA_BUCKET"
    assert "s3:GetObject" in hit.iam_actions


def test_scan_boto3_sqs_send_message_with_env_url():
    src = 'sqs.send_message(QueueUrl=os.environ.get("JOB_QUEUE_URL"), MessageBody=m)'
    hits = scan(src, "worker", "worker/jobs.py")
    hit = next(h for h in hits if h.kind == "sqs_queue")
    assert hit.env_var_ref == "JOB_QUEUE_URL"
    assert "sqs:SendMessage" in hit.iam_actions


def test_scan_boto3_secrets_manager():
    src = 'sm.get_secret_value(SecretId="prod/db/password")'
    hits = scan(src, "api", "api/secrets.py")
    hit = next(h for h in hits if h.kind == "secrets_manager_secret")
    assert hit.resource_name == "prod/db/password"
    assert "secretsmanager:GetSecretValue" in hit.iam_actions


def test_scan_boto3_dynamodb_table_resource():
    src = '''
    table = boto3.resource("dynamodb").Table("Orders")
    table.put_item(Item=item)
    '''
    hits = scan(src, "api", "api/orders.py")
    ddb_hits = [h for h in hits if h.kind == "dynamodb_table"]
    assert ddb_hits
    # The .Table("Orders") pattern uses name_group; the put_item line uses arg_keyword.
    names = {h.resource_name for h in ddb_hits}
    assert "Orders" in names


# ── @aws-sdk/client-* / JS-TS ───────────────────────────────────────────────

def test_scan_aws_js_sdk_put_object_command():
    src = '''
    const cmd = new PutObjectCommand({ Bucket: "user-uploads", Key, Body });
    await s3.send(cmd);
    '''
    hits = scan(src, "api", "api/handler.ts")
    h = next(h for h in hits if h.kind == "s3_bucket")
    assert h.resource_name == "user-uploads"
    assert "s3:PutObject" in h.iam_actions


def test_scan_aws_js_sdk_env_var():
    src = 'const cmd = new GetObjectCommand({ Bucket: process.env.MEDIA_BUCKET, Key });'
    hits = scan(src, "api", "api/handler.ts")
    h = next(h for h in hits if h.kind == "s3_bucket")
    assert h.env_var_ref == "MEDIA_BUCKET"


# ── Azure ───────────────────────────────────────────────────────────────────

def test_scan_azure_blob_container():
    src = 'client = blob_service.get_container_client("uploads")'
    hits = scan(src, "api", "api/blob.py")
    h = next(h for h in hits if h.kind == "blob_container")
    assert h.resource_name == "uploads"
    assert h.provider == "azure"


def test_scan_azure_keyvault_get_secret():
    src = 'val = secret_client.get_secret("db-password")'
    hits = scan(src, "api", "api/kv.py")
    h = next(h for h in hits if h.kind == "key_vault_secret")
    assert h.resource_name == "db-password"


# ── GCP ─────────────────────────────────────────────────────────────────────

def test_scan_gcs_bucket():
    src = 'bucket = storage.Client().bucket("user-uploads")'
    hits = scan(src, "api", "api/gcs.py")
    h = next(h for h in hits if h.kind == "gcs_bucket")
    assert h.resource_name == "user-uploads"
    assert "storage.objects.get" in h.iam_actions


def test_scan_firestore_collection():
    src = 'col = firestore.Client().collection("users")'
    hits = scan(src, "api", "api/db.py")
    h = next(h for h in hits if h.kind == "firestore_collection")
    assert h.resource_name == "users"


# ── False-positive guards ───────────────────────────────────────────────────

def test_scan_comments_are_ignored():
    src = '''
    # s3.put_object(Bucket="should-not-be-detected", Key=k)
    // s3.put_object(Bucket="also-should-not", Key=k)
    '''
    hits = scan(src, "api", "api/x.py")
    assert not hits, f"should have ignored comments, got: {hits}"


def test_scan_unrelated_code_produces_no_hits():
    src = '''
    def add(a, b):
        return a + b
    '''
    assert scan(src, "api", "api/math.py") == []
