"""Tests for Module B — declarative-IaC readers.

Each reader is exercised with a tiny in-memory file_provider.  The goal
is to verify (a) detection fires on the right markers, (b) resource
names + kinds + providers come out as expected, (c) parser tolerates
realistic config-file noise (placeholders, intrinsics, trailing
commas).
"""
from backend.orchestrator.agents.code_intelligence import (
    amplify_reader, serverless_reader, sam_reader, firebase_reader,
    existing_iac_detector,
)


def fp(files: dict[str, str]):
    """Build a sync FileProvider from a dict."""
    def _provider(path: str):
        return files.get(path)
    return _provider


# ── Amplify Gen 2 ───────────────────────────────────────────────────────────

def test_amplify_detect_positive_on_backend_ts():
    assert amplify_reader.detect(fp({"amplify/backend.ts": "defineBackend({})"}))


def test_amplify_detect_negative_when_no_backend_file():
    assert not amplify_reader.detect(fp({"package.json": "{}"}))


def test_amplify_parses_data_models_into_dynamodb_tables():
    files = {
        "amplify/backend.ts": "import { defineBackend } from '@aws-amplify/backend';",
        "amplify/data/resource.ts": """
            const schema = a.schema({
                Recipe: a.model({ title: a.string() }).authorization(...),
                Ingredient: a.model({ name: a.string() }),
            });
            export const data = defineData({ schema });
        """,
    }
    out = amplify_reader.read(fp(files))
    kinds = sorted({(r.kind, r.resource_name) for r in out})
    # AppSync API + one DynamoDB table per a.model()
    assert ("appsync_api", "") in kinds
    assert ("dynamodb_table", "Recipe") in kinds
    assert ("dynamodb_table", "Ingredient") in kinds


def test_amplify_custom_resolver_records_entry_not_lambda():
    """An AppSync custom resolver (`a.handler.custom({ entry, dataSource })`)
    is AppSync JS resolver code on a data source — NOT a Lambda.  Module B
    must record the entry path on the AppSync resource (for downstream
    scanning) and emit NO lambda_function / dynamodb_table.  Regression
    for recipe-ai (AppSync→Bedrock via HTTP data source, no models)."""
    files = {
        "amplify/backend.ts": "import { defineBackend } from '@aws-amplify/backend';",
        "amplify/data/resource.ts": """
            const schema = a.schema({
              BedrockResponse: a.customType({ body: a.string() }),
              askBedrock: a.query()
                .returns(a.ref("BedrockResponse"))
                .handler(a.handler.custom({ entry: "./bedrock.js", dataSource: "bedrockDS" })),
            });
            export const data = defineData({ schema });
        """,
    }
    out = amplify_reader.read(fp(files))
    assert not any(r.kind == "lambda_function" for r in out)
    assert not any(r.kind == "dynamodb_table" for r in out)
    appsync = next(r for r in out if r.kind == "appsync_api")
    assert appsync.properties.get("resolver_entries") == "amplify/data/bedrock.js"
    assert appsync.properties.get("backed_by") == "custom"  # no a.model()


def test_amplify_parses_storage_name():
    files = {
        "amplify/backend.ts": "defineBackend({})",
        "amplify/storage/resource.ts":
            "export const storage = defineStorage({ name: 'recipeImages' });",
    }
    out = amplify_reader.read(fp(files))
    storage = [r for r in out if r.kind == "s3_bucket"]
    assert len(storage) == 1
    assert storage[0].resource_name == "recipeImages"
    assert storage[0].provider == "aws"


def test_amplify_parses_auth_with_external_providers():
    files = {
        "amplify/backend.ts": "defineBackend({})",
        "amplify/auth/resource.ts": """
            export const auth = defineAuth({
                loginWith: {
                    email: true,
                    externalProviders: { google: {}, facebook: {} },
                },
            });
        """,
    }
    out = amplify_reader.read(fp(files))
    auth = [r for r in out if r.kind == "cognito_user_pool"]
    assert len(auth) == 1
    assert auth[0].properties["login_email"] == "True"
    assert "google" in auth[0].properties["external_providers"]
    assert "facebook" in auth[0].properties["external_providers"]


def test_amplify_function_from_extra_dirs():
    files = {
        "amplify/backend.ts": "defineBackend({})",
        "amplify/functions/imageProcessor/resource.ts":
            "export const myFn = defineFunction({ name: 'imageProcessor', entry: './handler.ts' });",
    }
    out = amplify_reader.read(fp(files), extra_function_dirs=("imageProcessor",))
    fns = [r for r in out if r.kind == "lambda_function"]
    assert len(fns) == 1
    assert fns[0].resource_name == "imageProcessor"
    assert fns[0].properties["entry"] == "./handler.ts"


# ── Serverless Framework ────────────────────────────────────────────────────

def test_serverless_aws_functions_and_resources():
    yaml = """
    service: my-app
    provider:
      name: aws
      runtime: nodejs20.x
      iam:
        role:
          statements:
            - Effect: Allow
              Action: s3:GetObject
              Resource: '*'
    functions:
      hello:
        handler: src/hello.handler
        events:
          - http:
              path: /hello
              method: get
    resources:
      Resources:
        UploadsBucket:
          Type: AWS::S3::Bucket
          Properties:
            BucketName: my-uploads
    """
    out = serverless_reader.read(fp({"serverless.yml": yaml}))
    by_kind = {(r.kind, r.resource_name): r for r in out}
    assert ("lambda_function", "hello") in by_kind
    assert ("s3_bucket", "my-uploads") in by_kind
    # Provider-level IAM merged onto the function.
    fn = by_kind[("lambda_function", "hello")]
    assert "s3:GetObject" in fn.iam_actions


def test_serverless_gcp_provider_emits_cloud_functions():
    yaml = """
    service: my-gcp-app
    provider:
      name: google
      runtime: nodejs20
    functions:
      ingest:
        handler: ingest
    """
    out = serverless_reader.read(fp({"serverless.yml": yaml}))
    assert len(out) == 1
    assert out[0].kind == "cloud_function"
    assert out[0].provider == "gcp"


def test_serverless_tolerates_env_placeholders():
    yaml = """
    service: ${env:SERVICE_NAME}
    provider:
      name: aws
      stage: ${opt:stage, 'dev'}
    functions:
      api:
        handler: ${self:custom.handler}
    """
    out = serverless_reader.read(fp({"serverless.yml": yaml}))
    assert len(out) == 1
    assert out[0].kind == "lambda_function"


# ── AWS SAM ─────────────────────────────────────────────────────────────────

def test_sam_detects_via_transform():
    tmpl = """
    AWSTemplateFormatVersion: '2010-09-09'
    Transform: AWS::Serverless-2016-10-31
    Resources:
      HelloFn:
        Type: AWS::Serverless::Function
        Properties:
          Runtime: nodejs20.x
          Handler: index.handler
    """
    assert sam_reader.detect(fp({"template.yaml": tmpl}))
    out = sam_reader.read(fp({"template.yaml": tmpl}))
    assert len(out) == 1
    assert out[0].kind == "lambda_function"
    assert out[0].resource_name == "HelloFn"


def test_sam_extracts_simpletable_as_dynamodb():
    tmpl = """
    Transform: AWS::Serverless-2016-10-31
    Resources:
      Items:
        Type: AWS::Serverless::SimpleTable
        Properties:
          TableName: items-prod
    """
    out = sam_reader.read(fp({"template.yaml": tmpl}))
    assert len(out) == 1
    assert out[0].kind == "dynamodb_table"
    assert out[0].resource_name == "items-prod"


def test_sam_picks_up_plain_cfn_resource_too():
    tmpl = """
    Transform: AWS::Serverless-2016-10-31
    Resources:
      Bucket:
        Type: AWS::S3::Bucket
        Properties:
          BucketName: sam-uploads
    """
    out = sam_reader.read(fp({"template.yaml": tmpl}))
    assert any(r.kind == "s3_bucket" and r.resource_name == "sam-uploads" for r in out)


def test_sam_negative_on_plain_cfn_without_transform():
    """Plain CloudFormation (no Serverless transform) is `existing_iac`
    territory, not SAM."""
    tmpl = """
    AWSTemplateFormatVersion: '2010-09-09'
    Resources:
      Bucket:
        Type: AWS::S3::Bucket
    """
    assert not sam_reader.detect(fp({"template.yaml": tmpl}))


# ── Firebase ────────────────────────────────────────────────────────────────

def test_firebase_detects_via_config_file():
    cfg = '{"hosting": {}, "firestore": {"rules": "firestore.rules"}}'
    assert firebase_reader.detect(fp({"firebase.json": cfg}))


def test_firebase_emits_resources_per_top_level_key():
    cfg = """
    {
      "hosting": {"public": "public"},
      "firestore": {"rules": "firestore.rules"},
      "storage": {"rules": "storage.rules"},
      "functions": []
    }
    """
    out = firebase_reader.read(fp({"firebase.json": cfg}))
    kinds = sorted({r.kind for r in out})
    assert "firestore_database" in kinds
    assert "gcs_bucket" in kinds
    assert "cloud_function" in kinds
    assert "cdn" in kinds        # hosting


def test_firebase_companion_files_still_detected_without_config():
    out = firebase_reader.read(fp({
        ".firebaserc": '{"projects": {"default": "my-proj"}}',
        "firestore.rules": "rules_version = '2';",
    }))
    assert any(r.kind == "firestore_database" for r in out)


def test_firebase_handler_discovery_picks_up_exports():
    handlers = firebase_reader.discover_function_handlers(fp({
        "functions/src/index.ts": """
            export const onCreate = async (event) => {};
            export const onDelete = (event) => {};
            export async function processItem(event) {}
        """,
    }))
    assert "onCreate" in handlers
    assert "onDelete" in handlers
    assert "processItem" in handlers


# ── existing_iac_detector ───────────────────────────────────────────────────

def test_existing_iac_detects_terraform_under_infra_dir():
    out = existing_iac_detector.detect(["infra/main.tf", "src/app.py"])
    assert len(out) == 1
    assert out[0].system == "terraform"
    assert out[0].path == "infra/main.tf"


def test_existing_iac_root_level_tf_file_detected():
    out = existing_iac_detector.detect(["main.tf"])
    assert out and out[0].system == "terraform"


def test_existing_iac_detects_pulumi():
    out = existing_iac_detector.detect(["Pulumi.yaml", "Pulumi.dev.yaml"])
    systems = {d.system for d in out}
    assert "pulumi" in systems


def test_existing_iac_detects_bicep_and_cdk_independently():
    out = existing_iac_detector.detect(["main.bicep", "cdk.json"])
    systems = {d.system for d in out}
    assert "bicep" in systems
    assert "cdk" in systems


def test_existing_iac_arm_template_at_known_filename():
    out = existing_iac_detector.detect(["azuredeploy.json"])
    assert out and out[0].system == "arm"


def test_existing_iac_ignores_random_yaml():
    out = existing_iac_detector.detect(["docker-compose.yml", "config.yaml"])
    assert out == []


def test_existing_iac_summarise_dedupes_systems():
    detections = existing_iac_detector.detect([
        "infra/main.tf", "infra/variables.tf", "Pulumi.yaml",
    ])
    systems, paths = existing_iac_detector.summarise(detections)
    assert systems == ["pulumi", "terraform"]
    assert "infra/main.tf" in paths
    assert "infra/variables.tf" in paths
    assert "Pulumi.yaml" in paths
