"""Phase 2 / Track E — Observability Resolver.

Detects telemetry / monitoring / error-tracking SDKs in the source and
turns them into `ObservabilityBackend` entries with infrastructure
hints the architecture_proposer reads:

  * `kind`            — `otlp` | `sentry` | `datadog` | `newrelic` | `prometheus`
  * `references`      — every call site we found (with file, line, snippet)
  * `needs_collector` — True for OTLP when no collector service is
                        already in the architecture: proposer adds one
                        synthetic collector deployment to the cluster.
  * `needs_sidecar`   — True for Datadog / New Relic APM agents — they
                        need to be injected as a sidecar (K8s) or
                        attached as a managed extension (App Service /
                        Cloud Run with sidecars).

Sentry and Prometheus default to (False, False): Sentry sends to a SaaS
endpoint so no infra is needed locally; Prometheus only requires a
scrape target which the proposer surfaces from `route_table` separately
(any service exposing `/metrics`).
"""
from __future__ import annotations
from dataclasses import dataclass, field
import re
from typing import Callable, Iterable

from backend.shared.schemas.pipeline_state import (
    CodeReference, ObservabilityBackend, ServiceInfo,
)


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class ObservabilityHit:
    kind:       str            # see _ALLOWED_KINDS
    file:       str
    line:       int
    sdk_label:  str            # "opentelemetry.api", "sentry.init", …
    snippet:    str = ""


_ALLOWED_KINDS = frozenset({"otlp", "sentry", "datadog", "newrelic", "prometheus"})


# ── Patterns ────────────────────────────────────────────────────────────────
# Each entry: (regex, kind, sdk_label).

_PATTERNS: tuple[tuple[str, str, str], ...] = (
    # ── OpenTelemetry / OTLP ──────────────────────────────────────
    # Python
    (r"""\bfrom\s+opentelemetry\b""",                 "otlp", "opentelemetry.python"),
    (r"""\bimport\s+opentelemetry\b""",               "otlp", "opentelemetry.python"),
    (r"""OTLP(?:Span|Metric|Log)Exporter""",          "otlp", "opentelemetry.exporter"),
    # JS/TS
    (r"""['"]@opentelemetry/api['"]""",               "otlp", "opentelemetry.js"),
    (r"""['"]@opentelemetry/sdk-node['"]""",          "otlp", "opentelemetry.js"),
    (r"""['"]@opentelemetry/exporter-trace-otlp""",   "otlp", "opentelemetry.js.exporter"),
    # Java
    (r"""\bio\.opentelemetry\b""",                    "otlp", "opentelemetry.java"),
    # .NET
    (r"""\busing\s+OpenTelemetry\b""",                "otlp", "opentelemetry.dotnet"),
    (r"""\.AddOpenTelemetry\s*\(""",                  "otlp", "opentelemetry.dotnet.add"),
    # Env-var ref — the exporter endpoint configured externally.
    (r"""OTEL_EXPORTER_OTLP_(?:ENDPOINT|TRACES_ENDPOINT|METRICS_ENDPOINT)""",
        "otlp", "opentelemetry.env"),

    # ── Sentry ────────────────────────────────────────────────────
    # Python
    (r"""\bimport\s+sentry_sdk\b""",                  "sentry", "sentry.python.import"),
    (r"""sentry_sdk\.init\s*\(""",                    "sentry", "sentry.python.init"),
    # JS/TS / Node
    (r"""['"]@sentry/(?:node|browser|nextjs|react|vue|nuxt|sveltekit|aws-serverless)['"]""",
        "sentry", "sentry.js"),
    (r"""Sentry\.init\s*\(""",                        "sentry", "sentry.js.init"),
    # Java
    (r"""\bio\.sentry\b""",                           "sentry", "sentry.java"),
    # .NET
    (r"""\bSentrySdk\.""",                            "sentry", "sentry.dotnet"),
    # Env-var ref
    (r"""\bSENTRY_DSN\b""",                           "sentry", "sentry.env"),

    # ── Datadog ───────────────────────────────────────────────────
    # Python
    (r"""\bimport\s+ddtrace\b""",                     "datadog", "datadog.python.ddtrace"),
    (r"""\bfrom\s+ddtrace\b""",                       "datadog", "datadog.python.ddtrace"),
    (r"""\bimport\s+datadog\b""",                     "datadog", "datadog.python"),
    # JS/TS
    (r"""['"]dd-trace['"]""",                         "datadog", "datadog.node.dd-trace"),
    (r"""require\(\s*['"]dd-trace['"]\s*\)""",        "datadog", "datadog.node.dd-trace"),
    # Java
    (r"""\bcom\.datadoghq\b""",                       "datadog", "datadog.java"),
    # .NET
    (r"""\bDatadog\.Trace\b""",                       "datadog", "datadog.dotnet"),
    # Env-vars
    (r"""\bDD_API_KEY\b""",                           "datadog", "datadog.env.api_key"),
    (r"""\bDD_AGENT_HOST\b""",                        "datadog", "datadog.env.agent_host"),

    # ── New Relic ─────────────────────────────────────────────────
    # Python
    (r"""\bimport\s+newrelic\b""",                    "newrelic", "newrelic.python"),
    (r"""\bnewrelic\.agent\.""",                      "newrelic", "newrelic.python.agent"),
    # JS/TS
    (r"""require\(\s*['"]newrelic['"]\s*\)""",        "newrelic", "newrelic.node.require"),
    (r"""['"]newrelic['"]""",                         "newrelic", "newrelic.node"),
    # Java
    (r"""\bcom\.newrelic\b""",                        "newrelic", "newrelic.java"),
    # Env-var
    (r"""\bNEW_RELIC_LICENSE_KEY\b""",                "newrelic", "newrelic.env"),

    # ── Prometheus exposure ───────────────────────────────────────
    # Python — prometheus_client
    (r"""\bfrom\s+prometheus_client\b""",             "prometheus", "prometheus.python"),
    (r"""\bimport\s+prometheus_client\b""",           "prometheus", "prometheus.python"),
    (r"""prometheus_client\.(?:start_http_server|make_asgi_app|make_wsgi_app)""",
        "prometheus", "prometheus.python.expose"),
    # JS/TS — prom-client
    (r"""['"]prom-client['"]""",                      "prometheus", "prometheus.node"),
    (r"""register\.metrics\s*\(""",                   "prometheus", "prometheus.node.register"),
    # Java / Spring
    (r"""micrometer-registry-prometheus""",           "prometheus", "prometheus.java.micrometer"),
    (r"""io\.micrometer\.prometheus""",               "prometheus", "prometheus.java.micrometer"),
    # Go
    (r"""['"]github\.com/prometheus/client_golang""", "prometheus", "prometheus.go"),
    # .NET — prometheus-net
    (r"""\bprometheus-net\b""",                       "prometheus", "prometheus.dotnet"),
)


# ── Mega-pattern for one-shot sandbox grep ───────────────────────────────────

_GREP_TRIGGERS: tuple[str, ...] = (
    # OTLP
    r"from\s+opentelemetry\b", r"import\s+opentelemetry\b",
    r"OTLP(?:Span|Metric|Log)Exporter",
    r"@opentelemetry/api", r"@opentelemetry/sdk-node",
    r"@opentelemetry/exporter-trace-otlp",
    r"io\.opentelemetry\b", r"using\s+OpenTelemetry\b",
    r"\.AddOpenTelemetry\(",
    r"OTEL_EXPORTER_OTLP_",
    # Sentry
    r"import\s+sentry_sdk\b", r"sentry_sdk\.init\(",
    r"@sentry/(?:node|browser|nextjs|react|vue|nuxt|sveltekit|aws-serverless)",
    r"Sentry\.init\(", r"io\.sentry\b", r"SentrySdk\.",
    r"\bSENTRY_DSN\b",
    # Datadog
    r"import\s+ddtrace\b", r"from\s+ddtrace\b", r"import\s+datadog\b",
    r"['\"]dd-trace['\"]", r"com\.datadoghq\b", r"Datadog\.Trace\b",
    r"\bDD_API_KEY\b", r"\bDD_AGENT_HOST\b",
    # New Relic
    r"import\s+newrelic\b", r"newrelic\.agent\.",
    r"require\(['\"]newrelic['\"]", r"['\"]newrelic['\"]",
    r"com\.newrelic\b", r"\bNEW_RELIC_LICENSE_KEY\b",
    # Prometheus
    r"from\s+prometheus_client\b", r"import\s+prometheus_client\b",
    r"prometheus_client\.(?:start_http_server|make_asgi_app|make_wsgi_app)",
    r"['\"]prom-client['\"]", r"register\.metrics\(",
    r"micrometer-registry-prometheus", r"io\.micrometer\.prometheus",
    r"github\.com/prometheus/client_golang",
    r"prometheus-net",
)


def build_grep_megapattern() -> str:
    """Coarse ERE matching any line that hints at an observability SDK."""
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED = tuple(
    (re.compile(p), kind, label) for p, kind, label in _PATTERNS
)


def scan_text(text: str, file: str) -> list[ObservabilityHit]:
    """Line-oriented scan; code comments dropped."""
    out: list[ObservabilityHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        for regex, kind, label in _COMPILED:
            if kind not in _ALLOWED_KINDS:
                continue
            if regex.search(line):
                out.append(ObservabilityHit(
                    kind=kind, file=file, line=lineno,
                    sdk_label=label, snippet=line[:200],
                ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[ObservabilityHit]:
    """Re-scan `filepath:lineno:content` grep output."""
    out: list[ObservabilityHit] = []
    for raw in lines:
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        filepath, lineno_s, content = parts
        try:
            base_line = int(lineno_s)
        except ValueError:
            continue
        for h in scan_text(content, filepath):
            h.line = base_line
            out.append(h)
    return out


# ── Resolve ──────────────────────────────────────────────────────────────────

# Kinds that need infrastructure beyond an SDK + SaaS endpoint.
_NEEDS_COLLECTOR = {"otlp"}
_NEEDS_SIDECAR   = {"datadog", "newrelic"}


def resolve(
    hits: list[ObservabilityHit],
    hit_to_service: Callable[[ObservabilityHit], str],
) -> list[ObservabilityBackend]:
    """Aggregate hits into one `ObservabilityBackend` entry per detected
    kind, attributing each call site to the service whose source contains it.

    `hit_to_service(hit) -> service_name` — supplied by the agent via
    a longest-prefix-match closure (see other resolvers for the pattern).
    """
    by_kind: dict[str, list[CodeReference]] = {}
    sdk_labels_by_kind: dict[str, set[str]] = {}
    for h in hits:
        if h.kind not in _ALLOWED_KINDS:
            continue
        svc = hit_to_service(h) or "(unknown)"
        by_kind.setdefault(h.kind, []).append(CodeReference(
            service_name=svc, file=h.file, line=h.line, snippet=h.snippet,
        ))
        sdk_labels_by_kind.setdefault(h.kind, set()).add(h.sdk_label)

    out: list[ObservabilityBackend] = []
    for kind, refs in by_kind.items():
        out.append(ObservabilityBackend(
            kind=kind,
            references=refs,
            needs_collector=(kind in _NEEDS_COLLECTOR),
            needs_sidecar=(kind in _NEEDS_SIDECAR),
        ))
    # Stable ordering — same input → same output (kind alphabetical).
    out.sort(key=lambda b: b.kind)
    return out


# ── File-path → service-name helper ──────────────────────────────────────────

def make_file_to_service(services: list[ServiceInfo]) -> Callable[[ObservabilityHit], str]:
    """Longest-prefix-match resolver, mirroring the other tracks.  Services
    with empty / "." paths act as a fallback for unmatched files."""
    norm: list[tuple[str, str]] = []
    fallback = ""
    for s in services:
        path = (s.path or "").replace("\\", "/").strip("/")
        if not path or path == ".":
            fallback = fallback or s.name
            continue
        norm.append((path + "/", s.name))
    norm.sort(key=lambda t: len(t[0]), reverse=True)

    def _resolve(hit: ObservabilityHit) -> str:
        fp = hit.file.replace("\\", "/").lstrip("/")
        for prefix, name in norm:
            if fp.startswith(prefix):
                return name
        return fallback

    return _resolve
