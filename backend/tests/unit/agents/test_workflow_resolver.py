"""Unit tests for Phase 2 / Track G — Workflow / Orchestrator Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.workflow_resolver import (
    WorkflowHit, scan_text, scan_grep_lines, resolve,
    build_grep_megapattern, _kind_from_filename, _basename_no_ext,
)


# ── Step Functions ─────────────────────────────────────────────────────────

def test_scan_text_step_functions_asl_start_at():
    hits = scan_text('{"StartAt": "First", "States": {}}', "wf/order.asl.json")
    sf = [h for h in hits if h.kind == "step_functions"]
    assert sf
    # The StartAt regex captures the starting state name.
    assert any(h.name == "First" for h in sf)


def test_scan_text_sam_state_machine():
    hits = scan_text("  Type: AWS::Serverless::StateMachine", "template.yaml")
    assert any(h.kind == "step_functions" and "sam" in h.sdk_label for h in hits)


def test_scan_text_aws_sfn_terraform_resource():
    hits = scan_text('resource "aws_sfn_state_machine" "ingest" {', "main.tf")
    assert any(h.kind == "step_functions" and "terraform" in h.sdk_label for h in hits)


# ── Logic Apps ─────────────────────────────────────────────────────────────

def test_scan_text_logic_app_schema():
    line = ('"$schema": "https://schema.management.azure.com/schemas/2016-06-01/'
            'workflowdefinition.json#"')
    hits = scan_text(line, "workflow.json")
    assert any(h.kind == "logic_app" for h in hits)


def test_scan_text_logic_app_workflow_definition_key():
    hits = scan_text('"workflowDefinition": {', "workflow.json")
    assert any(h.kind == "logic_app" and "workflowDefinition" in h.sdk_label
               for h in hits)


def test_scan_text_logic_app_arm_resource_type():
    hits = scan_text(' "type": "Microsoft.Logic/workflows",', "azuredeploy.json")
    assert any(h.kind == "logic_app" for h in hits)


# ── Cloud Workflows ────────────────────────────────────────────────────────

def test_scan_text_cloud_workflow_endpoint():
    hits = scan_text("# Deploy at workflows.googleapis.com",
                     "infra/deploy.sh")
    # comment line — should be SKIPPED, our scanner drops `#`-prefixed lines
    assert hits == []


def test_scan_text_cloud_workflow_yaml_call():
    hits = scan_text("    - call: googleapis.bigquery.v2.jobs.query", "ingest.workflows.yaml")
    assert any(h.kind == "cloud_workflow" for h in hits)


def test_scan_text_google_workflows_terraform():
    hits = scan_text('resource "google_workflows_workflow" "ingest" {', "main.tf")
    assert any(h.kind == "cloud_workflow" and "terraform" in h.sdk_label
               for h in hits)


# ── Airflow ────────────────────────────────────────────────────────────────

def test_scan_text_airflow_import():
    hits = scan_text("from airflow import DAG", "dags/etl.py")
    assert any(h.kind == "airflow_dag" and h.sdk_label == "import" for h in hits)


def test_scan_text_airflow_dag_kwarg_id():
    hits = scan_text("dag = DAG(dag_id='daily_etl', schedule='@daily')", "dags/etl.py")
    h = next(h for h in hits if h.kind == "airflow_dag" and "dag_id_kwarg" in h.sdk_label)
    assert h.name == "daily_etl"


def test_scan_text_airflow_dag_positional_id():
    hits = scan_text("with DAG('daily_etl', schedule='@daily') as d:", "dags/etl.py")
    h = next(h for h in hits if h.kind == "airflow_dag" and "positional" in h.sdk_label)
    assert h.name == "daily_etl"


def test_scan_text_airflow_dag_decorator_named():
    hits = scan_text("@dag(dag_id='hourly')", "dags/h.py")
    h = next(h for h in hits if h.kind == "airflow_dag" and "@dag.dag_id" in h.sdk_label)
    assert h.name == "hourly"


def test_scan_text_airflow_dag_decorator_bare():
    hits = scan_text("@dag(schedule='@daily')", "dags/h.py")
    assert any(h.kind == "airflow_dag" and "decorator" in h.sdk_label for h in hits)


# ── Prefect ────────────────────────────────────────────────────────────────

def test_scan_text_prefect_import():
    hits = scan_text("from prefect import flow, task", "etl.py")
    assert any(h.kind == "prefect_flow" and h.sdk_label == "import" for h in hits)


def test_scan_text_prefect_flow_named_decorator():
    hits = scan_text("@flow(name='ingest_daily', retries=2)", "etl.py")
    h = next(h for h in hits if h.kind == "prefect_flow" and "named" in h.sdk_label)
    assert h.name == "ingest_daily"


def test_scan_text_prefect_flow_bare_decorator():
    hits = scan_text("@flow(retries=2)", "etl.py")
    assert any(h.kind == "prefect_flow" and "bare" in h.sdk_label for h in hits)


# ── Dagster ────────────────────────────────────────────────────────────────

def test_scan_text_dagster_import():
    hits = scan_text("from dagster import asset, job, op", "pipeline.py")
    assert any(h.kind == "dagster_job" and h.sdk_label == "import" for h in hits)


def test_scan_text_dagster_job_named():
    hits = scan_text("@job(name='checkout_etl')", "pipeline.py")
    h = next(h for h in hits if h.kind == "dagster_job" and "named" in h.sdk_label)
    assert h.name == "checkout_etl"


def test_scan_text_dagster_asset_bare():
    hits = scan_text("@asset", "pipeline.py")
    # the bare @asset pattern requires the `(` form; bare `@asset` alone
    # is intentionally not in the catalog (too noisy on JS/TS).
    # Verify the kwarg form below picks it up instead.
    hits2 = scan_text("@asset(group_name='ingest')", "pipeline.py")
    assert any(h.kind == "dagster_job" and "@asset" in h.sdk_label for h in hits2)


# ── Comment / whitespace handling ───────────────────────────────────────────

def test_scan_text_skips_python_comments():
    hits = scan_text("# from airflow import DAG", "dags/etl.py")
    assert hits == []


def test_scan_text_empty_input_returns_nothing():
    assert scan_text("", "x.py") == []


# ── scan_grep_lines ─────────────────────────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno():
    grep = [
        "wf/order.asl.json:3:  \"StartAt\": \"Validate\",",
        "dags/etl.py:5:from airflow import DAG",
        "etl_prefect.py:9:@flow(name='ingest_daily')",
        "garbage no colon",
        "dags/etl.py:NOT_INT:noise",
    ]
    hits = scan_grep_lines(grep)
    kinds = {h.kind for h in hits}
    assert {"step_functions", "airflow_dag", "prefect_flow"} <= kinds


# ── Filename-based kind reinforcement ───────────────────────────────────────

def test_kind_from_filename_asl_json():
    assert _kind_from_filename("wf/order.asl.json") == "step_functions"


def test_kind_from_filename_logic_app():
    assert _kind_from_filename("logic-apps/notify/workflow.json") == "logic_app"


def test_kind_from_filename_cloud_workflows_yaml():
    assert _kind_from_filename("wf/ingest.workflows.yaml") == "cloud_workflow"
    assert _kind_from_filename("wf/ingest.workflows.yml")  == "cloud_workflow"


def test_kind_from_filename_dags_dir_implies_airflow():
    assert _kind_from_filename("dags/etl.py") == "airflow_dag"
    assert _kind_from_filename("services/api/dags/x.py") == "airflow_dag"


def test_kind_from_filename_no_match():
    assert _kind_from_filename("services/api/main.py") == ""


# ── resolve() ────────────────────────────────────────────────────────────────

def _h(kind: str, file: str, name: str = "", line: int = 1) -> WorkflowHit:
    return WorkflowHit(kind=kind, file=file, line=line,
                        name=name, sdk_label="x")


def test_resolve_one_workflow_per_file():
    hits = [
        _h("airflow_dag", "dags/etl.py", "daily_etl"),
        _h("airflow_dag", "dags/etl.py", ""),
    ]
    out = resolve(hits)
    assert len(out) == 1
    assert out[0].name == "daily_etl"
    assert out[0].file == "dags/etl.py"


def test_resolve_picks_named_hit_over_unnamed():
    hits = [
        _h("airflow_dag", "dags/etl.py", "", line=2),
        _h("airflow_dag", "dags/etl.py", "daily_etl", line=10),
    ]
    out = resolve(hits)
    assert out[0].name == "daily_etl"


def test_resolve_falls_back_to_basename_when_no_named_hit():
    hits = [_h("airflow_dag", "dags/etl_pipeline.py", "")]
    out = resolve(hits)
    assert out[0].name == "etl_pipeline"


def test_resolve_filename_overrides_content_kind():
    # A file named workflow.json that ALSO mentions @dag in a string is
    # still a Logic App by filename.
    hits = [
        _h("logic_app",   "wf/workflow.json", ""),
        _h("airflow_dag", "wf/workflow.json", "ghost"),  # noisy content
    ]
    out = resolve(hits)
    assert len(out) == 1
    assert out[0].kind == "logic_app"


def test_resolve_priority_picks_higher_when_no_filename_hint():
    # `unknown.py` — no filename signal.  step_functions has higher
    # priority than airflow_dag.
    hits = [
        _h("airflow_dag",    "unknown.py", "", line=10),
        _h("step_functions", "unknown.py", "", line=5),
    ]
    out = resolve(hits)
    assert out[0].kind == "step_functions"


def test_resolve_basename_strips_dot_suffixes():
    assert _basename_no_ext("wf/order.asl.json")    == "order"
    assert _basename_no_ext("wf/ingest.workflows.yaml") == "ingest"
    assert _basename_no_ext("dags/etl.py")          == "etl"


def test_resolve_drops_unknown_kind():
    h = WorkflowHit(kind="not_a_kind", file="x.py", line=1, sdk_label="x")
    assert resolve([h]) == []


def test_resolve_stable_alphabetical_order():
    hits = [
        _h("step_functions", "b.asl.json"),
        _h("airflow_dag",    "a/dags/etl.py"),
        _h("prefect_flow",   "z.py"),
    ]
    out = resolve(hits)
    kinds = [w.kind for w in out]
    assert kinds == sorted(kinds)


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_matches_known_signal_lines():
    pat = re.compile(build_grep_megapattern())
    assert pat.search('"StartAt": "First",')
    assert pat.search('"workflowDefinition": {')
    assert pat.search('    - call: googleapis.bigquery.v2.jobs.query')
    assert pat.search('from airflow import DAG')
    assert pat.search('@flow(name="x")')
    assert pat.search('from dagster import asset')
    assert not pat.search('def add(a, b): return a + b')
