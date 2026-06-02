"""Unit tests for the Phase 2 / Track A cloud SDK resolver.

The catalog itself is tested separately (`test_iam_catalog.py`).  These
tests focus on aggregation behaviour: dedup keys, env-var promotion,
per-service IAM rollup, and the file→service longest-prefix mapping.
"""
from backend.orchestrator.agents.code_intelligence.iam_catalog import (
    ScanHit, scan,
)
from backend.orchestrator.agents.code_intelligence.cloud_sdk_resolver import (
    resolve, make_file_to_service, build_grep_megapattern, scan_grep_lines,
)
from backend.shared.schemas.pipeline_state import ServiceInfo


def _hit(kind="s3_bucket", provider="aws", iam=("s3:PutObject",),
         name="", env="", file="api/x.py", line=1, label="boto3.S3") -> ScanHit:
    return ScanHit(
        kind=kind, provider=provider, iam_actions=tuple(iam),
        resource_name=name, env_var_ref=env, file=file, line=line,
        snippet="...", sdk_label=label,
    )


# ── Aggregation ─────────────────────────────────────────────────────────────

def test_two_hits_same_literal_name_merge_into_one_resource():
    hits = [
        _hit(name="uploads", iam=("s3:PutObject",), file="api/put.py", line=4),
        _hit(name="uploads", iam=("s3:GetObject",), file="api/get.py", line=9),
    ]
    out = resolve(hits, lambda h: "api")
    assert len(out.resources) == 1
    r = out.resources[0]
    assert r.name == "uploads"
    assert r.iam_actions == ["s3:GetObject", "s3:PutObject"]
    assert r.used_by_services == ["api"]
    assert len(r.references) == 2


def test_hits_with_different_literal_names_stay_separate():
    hits = [
        _hit(name="uploads"),
        _hit(name="thumbnails"),
    ]
    out = resolve(hits, lambda h: "api")
    assert {r.name for r in out.resources} == {"uploads", "thumbnails"}


def test_env_var_hit_alone_becomes_anonymous_named_resource():
    hits = [_hit(env="MEDIA_BUCKET", file="api/svc.py")]
    out = resolve(hits, lambda h: "api")
    assert len(out.resources) == 1
    r = out.resources[0]
    assert r.name == ""
    assert r.properties.get("env_var") == "MEDIA_BUCKET"


def test_literal_and_envvar_hits_for_same_resource_merge_when_keys_align():
    # Two literal hits with same name + one env-var-only hit → still 1 resource
    # for the literal, +1 separate for the env var (we cannot prove they're
    # the same without operator input).
    hits = [
        _hit(name="uploads"),
        _hit(name="uploads"),
        _hit(env="MEDIA_BUCKET"),
    ]
    out = resolve(hits, lambda h: "api")
    assert len(out.resources) == 2
    by_key = {(r.name, r.properties.get("env_var", "")): r for r in out.resources}
    assert ("uploads", "") in by_key
    assert ("", "MEDIA_BUCKET") in by_key


def test_per_service_iam_aggregation_unions_all_calls():
    hits = [
        _hit(name="b1", iam=("s3:PutObject",),
             file="api/handlers.py", line=10),
        _hit(name="b1", iam=("s3:GetObject",),
             file="api/views.py", line=22),
        _hit(name="q1", kind="sqs_queue", iam=("sqs:SendMessage",),
             file="worker/jobs.py", line=3, label="boto3.SQS"),
    ]
    def h2s(hit):
        return "api" if hit.file.startswith("api/") else "worker"
    out = resolve(hits, h2s)
    assert out.iam_by_service == {
        "api":    ["s3:GetObject", "s3:PutObject"],
        "worker": ["sqs:SendMessage"],
    }


def test_unknown_kind_is_silently_dropped():
    # Defensive: catalog vocab can lag behind schema; resolver must not
    # produce a CloudResourceRef with an unrecognised kind.
    h = _hit(kind="this_kind_does_not_exist")
    out = resolve([h], lambda _: "api")
    assert out.resources == []


def test_anonymous_hits_in_different_files_do_not_collapse():
    h1 = _hit(file="api/a.py")
    h2 = _hit(file="api/b.py")
    out = resolve([h1, h2], lambda _: "api")
    assert len(out.resources) == 2


def test_anonymous_declarative_and_dependency_hits_merge():
    """A name-less appsync from a declarative reader (Module B) and one
    from a dependency match (Module A) describe the SAME singular API —
    they must collapse to one resource even though their files differ."""
    h_dep = ScanHit(
        kind="appsync_api", provider="aws", iam_actions=("appsync:GraphQL",),
        resource_name="", env_var_ref="", file="package.json", line=0,
        snippet="@aws-amplify/api-graphql", sdk_label="amplify.api-graphql",
        detection_source="dependency",
    )
    h_decl = ScanHit(
        kind="appsync_api", provider="aws", iam_actions=("appsync:GraphQL",),
        resource_name="", env_var_ref="", file="amplify/data/resource.ts", line=3,
        snippet="defineData", sdk_label="amplify.data",
        detection_source="declarative",
    )
    out = resolve([h_dep, h_decl], lambda h: "amplify" if "amplify" in h.file else "root")
    appsync = [r for r in out.resources if r.kind == "appsync_api"]
    assert len(appsync) == 1
    # Merged resource carries both sdk labels and both owning services.
    assert set(appsync[0].used_by_services) == {"amplify", "root"}
    assert "amplify.api-graphql" in appsync[0].properties["sdk"]
    assert "amplify.data" in appsync[0].properties["sdk"]


def test_callsite_anonymous_not_merged_with_declarative_of_different_kind():
    """A call-site anonymous s3 and a declarative anonymous dynamodb are
    different kinds — they never group together regardless of source."""
    h_cs = _hit(kind="s3_bucket", file="api/a.py")  # callsite (default)
    h_decl = ScanHit(
        kind="dynamodb_table", provider="aws", iam_actions=("dynamodb:GetItem",),
        resource_name="", env_var_ref="", file="package.json", line=0,
        snippet="@aws-amplify/datastore", sdk_label="amplify.datastore",
        detection_source="dependency",
    )
    out = resolve([h_cs, h_decl], lambda _: "svc")
    assert len(out.resources) == 2


def test_sdk_labels_collected_into_properties():
    hits = [
        _hit(name="uploads", label="boto3.S3"),
        _hit(name="uploads", label="@aws-sdk.S3"),
    ]
    out = resolve(hits, lambda _: "api")
    assert len(out.resources) == 1
    assert out.resources[0].properties.get("sdk") == "@aws-sdk.S3,boto3.S3"


# ── make_file_to_service ─────────────────────────────────────────────────────

def test_file_to_service_longest_prefix_wins():
    services = [
        ServiceInfo(name="api",       path="services/api",       language="Python"),
        ServiceInfo(name="api-admin", path="services/api/admin", language="Python"),
        ServiceInfo(name="worker",    path="services/worker",    language="Python"),
    ]
    f2s = make_file_to_service(services)
    # admin nests INSIDE api — longest-prefix wins.
    assert f2s(_hit(file="services/api/admin/handlers.py")) == "api-admin"
    assert f2s(_hit(file="services/api/handlers.py")) == "api"
    assert f2s(_hit(file="services/worker/jobs.py")) == "worker"


def test_file_to_service_falls_back_to_root_service():
    services = [ServiceInfo(name="monolith", path=".", language="Python")]
    f2s = make_file_to_service(services)
    assert f2s(_hit(file="some/random/path.py")) == "monolith"


def test_file_to_service_returns_empty_when_no_match():
    services = [ServiceInfo(name="api", path="services/api", language="Python")]
    f2s = make_file_to_service(services)
    assert f2s(_hit(file="totally/unrelated.py")) == ""


# ── End-to-end via the real catalog ──────────────────────────────────────────

def test_end_to_end_scan_then_resolve():
    src_api = '''
    import boto3, os
    s3 = boto3.client("s3")
    def upload(k, d):
        s3.put_object(Bucket="user-uploads", Key=k, Body=d)
    def fetch(k):
        return s3.get_object(Bucket=os.environ["MEDIA_BUCKET"], Key=k)
    '''
    src_worker = '''
    sqs = boto3.client("sqs")
    sqs.send_message(QueueUrl=os.environ.get("JOB_QUEUE_URL"), MessageBody="x")
    '''
    hits = (
        scan(src_api,    "api",    "services/api/handlers.py") +
        scan(src_worker, "worker", "services/worker/jobs.py")
    )
    services = [
        ServiceInfo(name="api",    path="services/api",    language="Python"),
        ServiceInfo(name="worker", path="services/worker", language="Python"),
    ]
    out = resolve(hits, make_file_to_service(services))

    # One literal S3 bucket, one env-var S3 bucket, one env-var SQS queue.
    by_key = {(r.kind, r.name, r.properties.get("env_var", "")): r for r in out.resources}
    assert ("s3_bucket",  "user-uploads", "")             in by_key
    assert ("s3_bucket",  "",             "MEDIA_BUCKET") in by_key
    assert ("sqs_queue",  "",             "JOB_QUEUE_URL") in by_key

    assert out.iam_by_service["api"]    == ["s3:GetObject", "s3:PutObject"]
    assert out.iam_by_service["worker"] == ["sqs:SendMessage"]


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno_content():
    grep_output = [
        'services/api/handlers.py:42:    s3.put_object(Bucket="user-uploads", Key=k)',
        'services/worker/jobs.py:7:sqs.send_message(QueueUrl=os.environ["JOB_QUEUE_URL"], MessageBody=m)',
        'Binary file foo.bin matches',                          # noise — must be skipped
        'services/api/handlers.py:NOT_A_NUMBER:noise',          # malformed — must be skipped
    ]
    hits = scan_grep_lines(grep_output)
    by_kind = {h.kind: h for h in hits}
    assert "s3_bucket" in by_kind and "sqs_queue" in by_kind
    s3 = by_kind["s3_bucket"]
    assert s3.file == "services/api/handlers.py"
    assert s3.line == 42
    assert s3.resource_name == "user-uploads"
    q = by_kind["sqs_queue"]
    assert q.line == 7
    assert q.env_var_ref == "JOB_QUEUE_URL"


def test_megapattern_compiles_and_matches_known_call_sites():
    import re
    pat = re.compile(build_grep_megapattern())
    assert pat.search('s3.put_object(Bucket="x", Key=k)')
    assert pat.search('const cmd = new PutObjectCommand({ Bucket: "x" })')
    assert pat.search('client.get_container_client("uploads")')
    assert pat.search('bucket = storage.Client().bucket("x")')
    # An unrelated line shouldn't match.
    assert not pat.search('def add(a, b): return a + b')
