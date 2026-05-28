"""Unit tests for Phase 2 / Track C — Workload Kind Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.workload_kind_resolver import (
    resolve, scan_text, scan_grep_lines, hits_for_service,
    serverless_yml_has_functions, sam_template_has_function,
    host_json_is_function_app, serverless_extract_schedules,
    build_grep_megapattern,
    CronHit, HandlerHit,
)
from backend.shared.schemas.pipeline_state import ServiceInfo, ServiceKind


def _svc(name="svc", path=".", lang="Python", start="") -> ServiceInfo:
    return ServiceInfo(name=name, path=path, language=lang, start_command=start)


# ── scan_text: cron patterns ────────────────────────────────────────────────

def test_scan_text_spring_scheduled_cron():
    crons, _ = scan_text(
        """@Scheduled(cron = "0 0 * * * *")
        public void daily() {}""",
        file="src/Job.java",
    )
    assert len(crons) == 1
    assert crons[0].schedule == "0 0 * * * *"
    assert crons[0].sdk_label == "spring.@Scheduled"


def test_scan_text_nestjs_cron_literal():
    crons, _ = scan_text("@Cron('0 0 * * *')\nasync handleCron() {}", "src/cron.ts")
    assert crons and crons[0].schedule == "0 0 * * *"
    assert crons[0].sdk_label == "nestjs.@Cron"


def test_scan_text_nestjs_cron_preset_no_schedule():
    crons, _ = scan_text("@Cron(CronExpression.EVERY_HOUR)", "src/cron.ts")
    assert crons and crons[0].schedule == ""
    assert crons[0].sdk_label == "nestjs.@Cron.preset"


def test_scan_text_node_cron_schedule():
    crons, _ = scan_text(
        'cron.schedule("*/5 * * * *", () => doWork())', "jobs.js",
    )
    assert crons and crons[0].schedule == "*/5 * * * *"


def test_scan_text_apscheduler_decorator():
    crons, _ = scan_text(
        "@scheduled_job('cron', hour=3)\ndef nightly():\n    pass",
        "jobs.py",
    )
    assert crons and crons[0].schedule == ""
    assert crons[0].sdk_label == "apscheduler.@scheduled_job"


def test_scan_text_apscheduler_crontrigger():
    crons, _ = scan_text(
        "trigger = CronTrigger.from_crontab('0 */6 * * *')",
        "jobs.py",
    )
    assert crons and crons[0].schedule == "0 */6 * * *"


def test_scan_text_celery_beat_crontab():
    crons, _ = scan_text(
        "schedule = crontab(minute=0, hour=3)", "tasks.py",
    )
    assert crons and crons[0].sdk_label == "celery.beat.crontab"


def test_scan_text_github_actions_cron():
    crons, _ = scan_text(
        """on:
        schedule:
            - cron: '0 6 * * *'""",
        ".github/workflows/nightly.yml",
    )
    assert crons and crons[0].schedule == "0 6 * * *"


def test_scan_text_robfig_go_cron():
    crons, _ = scan_text(
        'c.AddFunc("0 30 * * * *", func() { run() })', "main.go",
    )
    assert crons and crons[0].schedule == "0 30 * * * *"


def test_scan_text_skips_python_comments():
    crons, _ = scan_text(
        '# @Scheduled(cron = "0 0 * * *")  fake', "x.py",
    )
    assert crons == []


# ── scan_text: handler patterns ─────────────────────────────────────────────

def test_scan_text_aws_lambda_python_named_handler():
    _, hs = scan_text(
        "def lambda_handler(event, context):\n    return {}", "lambda.py",
    )
    assert hs and hs[0].handler == "lambda_handler"
    assert hs[0].sdk_label == "aws.lambda.python"


def test_scan_text_aws_lambda_python_generic_handler():
    _, hs = scan_text(
        "def handler(event, context):\n    return {}", "x.py",
    )
    assert hs and hs[0].handler == "handler"


def test_scan_text_aws_lambda_js_exports_handler():
    _, hs = scan_text(
        "exports.handler = async (event) => ({})", "index.js",
    )
    assert hs and hs[0].handler == "handler"


def test_scan_text_aws_lambda_ts_export_const_handler():
    _, hs = scan_text(
        "export const handler = async (event) => ({})", "index.ts",
    )
    assert hs and hs[0].handler == "handler"


def test_scan_text_gcp_functions_framework_import():
    _, hs = scan_text(
        "from functions_framework import http\n@functions_framework.http\ndef f(req): pass",
        "main.py",
    )
    assert hs
    assert {h.sdk_label for h in hs} >= {"gcp.functions_framework"}


def test_scan_text_azure_functions_python_main():
    _, hs = scan_text(
        "def main(req: func.HttpRequest) -> func.HttpResponse:\n    pass",
        "fn/__init__.py",
    )
    assert hs and hs[0].sdk_label == "azure.functions.python"
    assert hs[0].handler == "main"


# ── scan_grep_lines: parses real grep output ───────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno_content():
    grep = [
        "src/jobs.py:12:@scheduled_job('cron', hour=3)",
        "src/handlers/index.ts:5:export const handler = async (event) => ({})",
        "garbage with no colon line",
        "src/jobs.py:NOT_A_NUMBER:noise",
    ]
    crons, hs = scan_grep_lines(grep)
    assert len(crons) == 1 and crons[0].line == 12
    assert len(hs)    == 1 and hs[0].line == 5


# ── Config-file signal helpers ──────────────────────────────────────────────

def test_serverless_yml_has_functions_detects_block():
    assert serverless_yml_has_functions("""service: my-svc
functions:
  hello:
    handler: index.handler
""")
    assert not serverless_yml_has_functions("service: my-svc\nprovider: aws\n")


def test_sam_template_has_function_detects_type():
    assert sam_template_has_function("""Resources:
  MyFn:
    Type: AWS::Serverless::Function
""")
    assert not sam_template_has_function("Resources:\n  MyFn:\n    Type: AWS::S3::Bucket\n")


def test_host_json_is_function_app_detects_typical_keys():
    assert host_json_is_function_app('{"version":"2.0","extensions":{}}')
    assert host_json_is_function_app('{"version":"2.0","logging":{"logLevel":{}}}')
    # Random JSON without function-app keys
    assert not host_json_is_function_app('{"name":"foo"}')


def test_serverless_extract_schedules_handles_unquoted_cron_and_rate():
    yml = """functions:
  hello:
    events:
      - schedule: cron(0 12 * * ? *)
      - schedule: rate(5 minutes)
  goodbye:
    events:
      - schedule: '0 6 * * *'
"""
    out = serverless_extract_schedules(yml)
    assert "cron(0 12 * * ? *)" in out
    assert "rate(5 minutes)"   in out
    assert "0 6 * * *"          in out


# ── hits_for_service ────────────────────────────────────────────────────────

def test_hits_for_service_filters_by_path_prefix():
    crons = [CronHit(file="services/api/jobs.py", line=1, schedule="* * * * *",
                     sdk_label="x")]
    hs = [HandlerHit(file="services/worker/index.js", line=1, handler="h",
                     sdk_label="y")]
    svc_api = _svc(name="api", path="services/api")
    c, h = hits_for_service(crons, hs, svc_api)
    assert len(c) == 1 and len(h) == 0


def test_hits_for_service_root_accepts_all():
    crons = [CronHit(file="anywhere.py", line=1, schedule="*", sdk_label="x")]
    hs = [HandlerHit(file="anywhere.js", line=1, handler="h", sdk_label="y")]
    c, h = hits_for_service(crons, hs, _svc(path="."))
    assert len(c) == 1 and len(h) == 1


# ── resolve(): precedence ────────────────────────────────────────────────────

def test_resolve_host_json_makes_function():
    out = resolve(_svc(), host_json='{"version":"2.0","extensions":{}}')
    assert out.kind == ServiceKind.FUNCTION


def test_resolve_sam_template_makes_function():
    out = resolve(_svc(), sam_template=
        "Resources:\n  MyFn:\n    Type: AWS::Serverless::Function\n")
    assert out.kind == ServiceKind.FUNCTION


def test_resolve_serverless_with_schedule_promotes_to_cron_job():
    yml = """functions:
  hello:
    handler: handler.hello
    events:
      - schedule: cron(0 12 * * ? *)
"""
    out = resolve(_svc(), serverless_yml=yml)
    assert out.kind == ServiceKind.CRON_JOB
    assert out.schedule == "cron(0 12 * * ? *)"


def test_resolve_serverless_no_schedule_is_plain_function():
    yml = """functions:
  hello:
    handler: handler.hello
    events:
      - http: GET /hello
"""
    out = resolve(_svc(), serverless_yml=yml)
    assert out.kind == ServiceKind.FUNCTION
    assert out.schedule == ""


def test_resolve_cron_hits_become_cron_job():
    cron = CronHit(file="x.py", line=10, schedule="0 0 * * *",
                   sdk_label="spring.@Scheduled")
    out = resolve(_svc(), cron_hits=[cron])
    assert out.kind == ServiceKind.CRON_JOB
    assert out.schedule == "0 0 * * *"


def test_resolve_handler_hits_become_function():
    h = HandlerHit(file="lambda.py", line=1, handler="lambda_handler",
                   sdk_label="aws.lambda.python")
    out = resolve(_svc(), handler_hits=[h])
    assert out.kind == ServiceKind.FUNCTION
    assert out.handler == "lambda_handler"


def test_resolve_serverless_outranks_source_hits():
    # Both signals present — serverless config wins.
    cron = CronHit(file="x.py", line=1, schedule="0 0 * * *",
                   sdk_label="apscheduler.@scheduled_job")
    yml = "functions:\n  hello:\n    handler: a.b\n"
    out = resolve(_svc(), cron_hits=[cron], serverless_yml=yml)
    assert out.kind == ServiceKind.FUNCTION  # no cron schedule in YAML → FUNCTION


def test_resolve_cron_outranks_handler_hit():
    cron = CronHit(file="x.py", line=1, schedule="0 0 * * *", sdk_label="X")
    h = HandlerHit(file="x.py", line=1, handler="handler", sdk_label="Y")
    out = resolve(_svc(), cron_hits=[cron], handler_hits=[h])
    assert out.kind == ServiceKind.CRON_JOB


def test_resolve_worker_heuristic_by_name():
    out = resolve(_svc(name="image-worker"))
    assert out.kind == ServiceKind.WORKER


def test_resolve_worker_heuristic_by_celery_command():
    out = resolve(_svc(start="celery -A app worker --loglevel=info"))
    assert out.kind == ServiceKind.WORKER


def test_resolve_no_signals_returns_kind_none():
    out = resolve(_svc())
    assert out.kind is None


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_compiles_and_matches_known_lines():
    pat = re.compile(build_grep_megapattern())
    assert pat.search("@Scheduled(cron = \"0 0 * * *\")")
    assert pat.search("@Cron('0 0 * * *')")
    assert pat.search("cron.schedule('* * * * *', fn)")
    assert pat.search("def lambda_handler(event, context):")
    assert pat.search("exports.handler = async () => ({})")
    assert pat.search("from functions_framework import http")
    assert not pat.search("def add(a, b): return a + b")
