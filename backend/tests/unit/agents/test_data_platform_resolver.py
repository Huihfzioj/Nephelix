"""Unit tests for Phase 2 / Track H — Data Platform Integration Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.data_platform_resolver import (
    DataPlatformHit, scan_text, scan_grep_lines, resolve,
    make_file_to_service, build_grep_megapattern, file_implies_kind,
)
from backend.shared.schemas.pipeline_state import ServiceInfo


# ── BigQuery ───────────────────────────────────────────────────────────────

def test_scan_text_bigquery_python_import():
    hits = scan_text("from google.cloud import bigquery", "m.py")
    assert any(h.kind == "bigquery" for h in hits)


def test_scan_text_bigquery_client_ctor():
    hits = scan_text("client = bigquery.Client(project='analytics-prod')", "m.py")
    assert any(h.kind == "bigquery" and "client" in h.sdk_label for h in hits)


def test_scan_text_bigquery_node():
    hits = scan_text("import { BigQuery } from '@google-cloud/bigquery';", "m.ts")
    assert any(h.kind == "bigquery" and "node" in h.sdk_label for h in hits)


def test_scan_text_bigquery_dep_in_requirements():
    hits = scan_text("google-cloud-bigquery==3.21.0", "requirements.txt")
    assert any(h.kind == "bigquery" and "dep" in h.sdk_label for h in hits)


# ── Snowflake ──────────────────────────────────────────────────────────────

def test_scan_text_snowflake_python_import():
    hits = scan_text("import snowflake.connector", "m.py")
    assert any(h.kind == "snowflake" and "python" in h.sdk_label for h in hits)


def test_scan_text_snowflake_connect_call():
    hits = scan_text(
        "conn = snowflake.connector.connect(account='abc-xy12', user=u)", "m.py",
    )
    assert any(h.kind == "snowflake" and "connect" in h.sdk_label for h in hits)


def test_scan_text_snowflake_sqlalchemy_url():
    hits = scan_text(
        "create_engine('snowflake://user:pw@account/db')", "m.py",
    )
    assert any(h.kind == "snowflake" and "sqlalchemy.url" in h.sdk_label for h in hits)


def test_scan_text_snowflake_env_var():
    hits = scan_text("SNOWFLAKE_ACCOUNT=abc-xy12", ".env")
    assert any(h.kind == "snowflake" and "env" in h.sdk_label for h in hits)


# ── Redshift ───────────────────────────────────────────────────────────────

def test_scan_text_redshift_python_connector():
    hits = scan_text("import redshift_connector", "m.py")
    assert any(h.kind == "redshift" for h in hits)


def test_scan_text_redshift_endpoint_in_config():
    hits = scan_text(
        "DATABASE_URL=postgres://u:p@my-cluster.abc.us-east-1.redshift.amazonaws.com:5439/db",
        ".env",
    )
    assert any(h.kind == "redshift" and "endpoint" in h.sdk_label for h in hits)


def test_scan_text_redshift_aws_sdk_js():
    hits = scan_text("import { RedshiftDataClient } from '@aws-sdk/client-redshift-data';", "m.ts")
    assert any(h.kind == "redshift" and "@aws-sdk" in h.sdk_label for h in hits)


# ── Databricks ─────────────────────────────────────────────────────────────

def test_scan_text_databricks_sql_connect():
    hits = scan_text(
        "from databricks import sql\nconn = databricks.sql.connect(server_hostname='x')",
        "m.py",
    )
    labels = {h.sdk_label for h in hits if h.kind == "databricks"}
    assert "databricks.python" in labels
    assert "databricks.sql.connect" in labels


def test_scan_text_databricks_dbutils():
    hits = scan_text("dbutils.fs.ls('/mnt/data')", "m.py")
    assert any(h.kind == "databricks" and "dbutils" in h.sdk_label for h in hits)


def test_scan_text_databricks_env_var():
    hits = scan_text("DATABRICKS_HOST=https://adb-x.azuredatabricks.net", ".env")
    assert any(h.kind == "databricks" and "env" in h.sdk_label for h in hits)


# ── dbt ────────────────────────────────────────────────────────────────────

def test_scan_text_dbt_project_profile_key():
    hits = scan_text("profile: 'analytics'", "dbt_project.yml")
    assert any(h.kind == "dbt" and "profile" in h.sdk_label for h in hits)


def test_scan_text_dbt_project_target_path():
    hits = scan_text("target-path: target", "dbt_project.yml")
    assert any(h.kind == "dbt" and "target_path" in h.sdk_label for h in hits)


def test_scan_text_dbt_adapter_dep():
    hits = scan_text("dbt-snowflake==1.7.0", "requirements.txt")
    assert any(h.kind == "dbt" and "adapter.dep" in h.sdk_label for h in hits)


def test_scan_text_dbt_cli_invocation():
    hits = scan_text("RUN dbt run --target prod", "Dockerfile")
    assert any(h.kind == "dbt" and "cli" in h.sdk_label for h in hits)


def test_scan_text_dbt_python_import():
    hits = scan_text("from dbt.adapters.bigquery import BigQueryAdapter", "macros/x.py")
    assert any(h.kind == "dbt" and "python.import" in h.sdk_label for h in hits)


# ── Comment / control rejection ─────────────────────────────────────────────

def test_scan_text_skips_comments():
    hits = scan_text("# import snowflake.connector", "m.py")
    assert hits == []


def test_scan_text_unrelated_code_no_hits():
    assert scan_text("def add(a, b): return a + b", "m.py") == []


# ── scan_grep_lines ─────────────────────────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno():
    grep = [
        "services/etl/main.py:1:from google.cloud import bigquery",
        "services/etl/conn.py:5:import snowflake.connector",
        "dbt_project.yml:3:profile: 'analytics'",
        "garbage no colon",
        "x.py:NOT_INT:nope",
    ]
    hits = scan_grep_lines(grep)
    kinds = {h.kind for h in hits}
    assert {"bigquery", "snowflake", "dbt"} <= kinds


# ── file_implies_kind ───────────────────────────────────────────────────────

def test_file_implies_kind_dbt_project_yml():
    assert file_implies_kind("dbt/analytics/dbt_project.yml") == "dbt"


def test_file_implies_kind_no_match():
    assert file_implies_kind("services/api/main.py") == ""


# ── resolve() ────────────────────────────────────────────────────────────────

def _h(kind: str, file: str = "m.py", label: str = "lbl") -> DataPlatformHit:
    return DataPlatformHit(kind=kind, file=file, line=1, sdk_label=label)


def test_resolve_groups_per_kind():
    hits = [
        _h("bigquery",  file="services/etl/a.py"),
        _h("bigquery",  file="services/etl/b.py"),
        _h("snowflake", file="services/etl/c.py"),
    ]
    out = resolve(hits, lambda _: "etl")
    by_kind = {d.kind: d for d in out}
    assert {"bigquery", "snowflake"} == set(by_kind)
    assert len(by_kind["bigquery"].references) == 2


def test_resolve_external_warehouses_no_provisioning():
    for k in ("bigquery", "snowflake", "redshift", "databricks"):
        out = resolve([_h(k)], lambda _: "etl")
        assert out[0].requires_provisioning is False, k


def test_resolve_dbt_requires_provisioning_when_files_present():
    out = resolve([_h("dbt", file="dbt_project.yml")], lambda _: "etl")
    assert out[0].requires_provisioning is True


def test_resolve_unknown_kind_dropped():
    h = DataPlatformHit(kind="not_a_real_warehouse", file="x.py",
                         line=1, sdk_label="x")
    assert resolve([h], lambda _: "api") == []


def test_resolve_alphabetical_order():
    hits = [_h("snowflake"), _h("databricks"), _h("bigquery")]
    out = resolve(hits, lambda _: "etl")
    assert [d.kind for d in out] == sorted(d.kind for d in out)


def test_resolve_attributes_references_to_service():
    hits = [
        _h("bigquery", file="services/etl/a.py"),
        _h("bigquery", file="services/api/b.py"),
    ]
    def h2s(h):
        return "etl" if "services/etl/" in h.file else "api"
    out = resolve(hits, h2s)
    svcs = {r.service_name for r in out[0].references}
    assert svcs == {"etl", "api"}


# ── make_file_to_service ────────────────────────────────────────────────────

def test_make_file_to_service_longest_prefix_wins():
    services = [
        ServiceInfo(name="etl", path="services/etl", language="Python"),
        ServiceInfo(name="api", path="services/api", language="Python"),
    ]
    f2s = make_file_to_service(services)
    h = DataPlatformHit(kind="bigquery", file="services/etl/job.py",
                         line=1, sdk_label="x")
    assert f2s(h) == "etl"


def test_make_file_to_service_root_service_fallback():
    services = [ServiceInfo(name="mono", path=".", language="Python")]
    f2s = make_file_to_service(services)
    h = DataPlatformHit(kind="bigquery", file="anywhere/x.py", line=1, sdk_label="x")
    assert f2s(h) == "mono"


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_matches_known_call_sites():
    pat = re.compile(build_grep_megapattern(), re.MULTILINE)
    assert pat.search("from google.cloud import bigquery")
    assert pat.search("import snowflake.connector")
    assert pat.search("databricks.sql.connect(server_hostname='x')")
    assert pat.search("RUN dbt run --target prod")
    assert pat.search(
        "DATABASE_URL=postgres://u:p@cluster.abc.redshift.amazonaws.com/db"
    )
    assert not pat.search("def add(a, b): return a + b")
