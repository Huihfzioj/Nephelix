"""Unit tests for Phase 2 / Track E — Observability Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.observability_resolver import (
    ObservabilityHit, scan_text, scan_grep_lines, resolve,
    make_file_to_service, build_grep_megapattern,
)
from backend.shared.schemas.pipeline_state import ServiceInfo


# ── OTLP ───────────────────────────────────────────────────────────────────

def test_scan_text_opentelemetry_python_import():
    hits = scan_text("from opentelemetry import trace", "m.py")
    assert any(h.kind == "otlp" and "opentelemetry.python" in h.sdk_label for h in hits)


def test_scan_text_otlp_exporter():
    hits = scan_text(
        "from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter",
        "m.py",
    )
    kinds = {h.sdk_label for h in hits if h.kind == "otlp"}
    assert "opentelemetry.exporter" in kinds


def test_scan_text_opentelemetry_js():
    hits = scan_text("import { trace } from '@opentelemetry/api';", "m.ts")
    assert any(h.kind == "otlp" and "opentelemetry.js" in h.sdk_label for h in hits)


def test_scan_text_otel_env_var():
    hits = scan_text(
        "export OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4317", "dotenv.sh",
    )
    assert any(h.kind == "otlp" and h.sdk_label == "opentelemetry.env" for h in hits)


# ── Sentry ─────────────────────────────────────────────────────────────────

def test_scan_text_sentry_python_init():
    hits = scan_text(
        "import sentry_sdk\nsentry_sdk.init(dsn=os.getenv('SENTRY_DSN'))",
        "m.py",
    )
    labels = {h.sdk_label for h in hits if h.kind == "sentry"}
    assert "sentry.python.import" in labels
    assert "sentry.python.init"   in labels


def test_scan_text_sentry_node_package():
    hits = scan_text("import * as Sentry from '@sentry/node';", "m.ts")
    assert any(h.kind == "sentry" and "sentry.js" in h.sdk_label for h in hits)


def test_scan_text_sentry_dsn_env():
    hits = scan_text("SENTRY_DSN=https://abc@sentry.io/1", ".env")
    assert any(h.kind == "sentry" and h.sdk_label == "sentry.env" for h in hits)


# ── Datadog ────────────────────────────────────────────────────────────────

def test_scan_text_datadog_python_ddtrace():
    hits = scan_text("from ddtrace import patch_all", "m.py")
    assert any(h.kind == "datadog" and "ddtrace" in h.sdk_label for h in hits)


def test_scan_text_datadog_node_require():
    hits = scan_text("const tracer = require('dd-trace').init();", "m.js")
    assert any(h.kind == "datadog" and "dd-trace" in h.sdk_label for h in hits)


def test_scan_text_dd_env_vars():
    hits = scan_text("DD_API_KEY=abc\nDD_AGENT_HOST=localhost", ".env")
    labels = {h.sdk_label for h in hits if h.kind == "datadog"}
    assert "datadog.env.api_key"    in labels
    assert "datadog.env.agent_host" in labels


# ── New Relic ──────────────────────────────────────────────────────────────

def test_scan_text_newrelic_python():
    hits = scan_text("import newrelic.agent\nnewrelic.agent.initialize()", "m.py")
    labels = {h.sdk_label for h in hits if h.kind == "newrelic"}
    assert {"newrelic.python", "newrelic.python.agent"} <= labels


def test_scan_text_newrelic_node_require():
    hits = scan_text("require('newrelic');", "index.js")
    assert any(h.kind == "newrelic" for h in hits)


def test_scan_text_newrelic_env_var():
    hits = scan_text("NEW_RELIC_LICENSE_KEY=xyz", ".env")
    assert any(h.kind == "newrelic" and h.sdk_label == "newrelic.env" for h in hits)


# ── Prometheus ─────────────────────────────────────────────────────────────

def test_scan_text_prometheus_python_client_import():
    hits = scan_text("from prometheus_client import Counter, generate_latest", "m.py")
    assert any(h.kind == "prometheus" for h in hits)


def test_scan_text_prometheus_python_expose():
    hits = scan_text(
        "app.mount('/metrics', prometheus_client.make_asgi_app())", "m.py",
    )
    assert any(h.kind == "prometheus" and "expose" in h.sdk_label for h in hits)


def test_scan_text_prometheus_node_prom_client():
    hits = scan_text("import { register } from 'prom-client';", "m.ts")
    assert any(h.kind == "prometheus" and "prometheus.node" in h.sdk_label for h in hits)


def test_scan_text_prometheus_java_micrometer():
    hits = scan_text("implementation 'io.micrometer:micrometer-registry-prometheus:1.12.0'", "build.gradle")
    assert any(h.kind == "prometheus" and "micrometer" in h.sdk_label for h in hits)


# ── Comment / control rejection ─────────────────────────────────────────────

def test_scan_text_skips_comments():
    hits = scan_text("# import sentry_sdk", "m.py")
    assert hits == []


def test_scan_text_unrelated_code_no_hits():
    assert scan_text("def add(a, b): return a + b", "m.py") == []


# ── scan_grep_lines ─────────────────────────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno():
    grep = [
        "services/api/obs.py:5:import sentry_sdk",
        "services/api/main.py:1:from opentelemetry import trace",
        "noise no colon",
        "services/api/obs.py:NOT_INT:noise",
    ]
    hits = scan_grep_lines(grep)
    kinds = {h.kind for h in hits}
    assert {"sentry", "otlp"} <= kinds


# ── resolve() ────────────────────────────────────────────────────────────────

def _h(kind: str, file: str = "m.py", label: str = "lbl") -> ObservabilityHit:
    return ObservabilityHit(kind=kind, file=file, line=1, sdk_label=label)


def test_resolve_otlp_needs_collector():
    out = resolve([_h("otlp")], lambda _: "api")
    assert len(out) == 1
    b = out[0]
    assert b.kind == "otlp"
    assert b.needs_collector is True
    assert b.needs_sidecar  is False


def test_resolve_datadog_needs_sidecar():
    out = resolve([_h("datadog")], lambda _: "api")
    b = out[0]
    assert b.needs_sidecar  is True
    assert b.needs_collector is False


def test_resolve_newrelic_needs_sidecar():
    out = resolve([_h("newrelic")], lambda _: "api")
    assert out[0].needs_sidecar is True


def test_resolve_sentry_needs_neither():
    out = resolve([_h("sentry")], lambda _: "api")
    b = out[0]
    assert b.needs_collector is False
    assert b.needs_sidecar   is False


def test_resolve_prometheus_needs_neither():
    out = resolve([_h("prometheus")], lambda _: "api")
    b = out[0]
    assert b.needs_collector is False
    assert b.needs_sidecar   is False


def test_resolve_aggregates_per_kind_across_services():
    hits = [
        _h("sentry", file="services/api/obs.py"),
        _h("sentry", file="services/worker/jobs.py"),
        _h("otlp",   file="services/api/main.py"),
    ]
    def h2s(h):
        return "api" if h.file.startswith("services/api/") else "worker"
    out = resolve(hits, h2s)
    by_kind = {b.kind: b for b in out}
    assert {"sentry", "otlp"} == set(by_kind)
    sentry = by_kind["sentry"]
    assert len(sentry.references) == 2
    assert {r.service_name for r in sentry.references} == {"api", "worker"}


def test_resolve_unknown_kind_is_dropped():
    h = ObservabilityHit(kind="not_a_real_backend", file="x.py",
                         line=1, sdk_label="bad")
    assert resolve([h], lambda _: "api") == []


def test_resolve_returns_stable_alphabetical_order():
    hits = [
        _h("sentry", file="a.py"),
        _h("datadog", file="b.py"),
        _h("otlp", file="c.py"),
    ]
    out = resolve(hits, lambda _: "api")
    assert [b.kind for b in out] == sorted(b.kind for b in out)


# ── make_file_to_service ────────────────────────────────────────────────────

def test_make_file_to_service_longest_prefix_wins():
    services = [
        ServiceInfo(name="api",       path="services/api",       language="Python"),
        ServiceInfo(name="api-admin", path="services/api/admin", language="Python"),
        ServiceInfo(name="worker",    path="services/worker",    language="Python"),
    ]
    f2s = make_file_to_service(services)
    h_admin = ObservabilityHit(kind="sentry", file="services/api/admin/x.py",
                               line=1, sdk_label="x")
    h_api   = ObservabilityHit(kind="sentry", file="services/api/x.py",
                               line=1, sdk_label="x")
    h_other = ObservabilityHit(kind="sentry", file="unrelated/x.py",
                               line=1, sdk_label="x")
    assert f2s(h_admin) == "api-admin"
    assert f2s(h_api)   == "api"
    assert f2s(h_other) == ""


def test_make_file_to_service_root_service_acts_as_fallback():
    services = [ServiceInfo(name="mono", path=".", language="Python")]
    f2s = make_file_to_service(services)
    h = ObservabilityHit(kind="sentry", file="anywhere/x.py", line=1, sdk_label="x")
    assert f2s(h) == "mono"


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_matches_known_lines():
    pat = re.compile(build_grep_megapattern())
    assert pat.search("from opentelemetry import trace")
    assert pat.search("sentry_sdk.init(dsn=os.getenv('SENTRY_DSN'))")
    assert pat.search("from ddtrace import patch_all")
    assert pat.search("require('newrelic');")
    assert pat.search("from prometheus_client import Counter")
    assert not pat.search("def add(a, b): return a + b")
