"""Phase 2 / Track C — Workload Kind Resolver.

Decides whether a service should actually deploy as a long-running
container, a scheduled job, a FaaS handler, or a background worker by
combining three signal sources:

  1. Grepped source code — cron decorators (Spring `@Scheduled`,
     NestJS `@Cron`, APScheduler `@scheduled_job`, Hangfire
     `RecurringJob`, `node-cron`, `cron.schedule`, …) and FaaS
     handler exports (`def lambda_handler`, `exports.handler`,
     `functions_framework`, Azure `func.HttpRequest`).
  2. Serverless framework config files — `serverless.yml`, AWS SAM
     `template.yaml`, Azure Functions `host.json`.
  3. GitHub Actions workflow YAMLs — `on: schedule: cron:` triggers
     that indicate scripts the operator expects to run periodically.

The resolver is a pure function so it's testable without the agent.
Source acquisition is the caller's responsibility (the
code_intelligence agent does a single sandbox grep + targeted reads
of the small set of config files).

Output
------
`WorkloadShape` carries:
  * `kind`         — `ServiceKind.FUNCTION`, `CRON_JOB`, `WORKER`,
                     `BATCH_JOB`, or `None` (leave the service alone).
  * `schedule`     — cron expression when detectable; "" otherwise.
  * `handler`      — `module:function` (Python) / `file.exports` (JS)
                     when detectable; "" otherwise.
  * `reasons`      — human-readable explanation for logs / operator UI.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import re
from typing import Iterable, Optional

from backend.shared.schemas.pipeline_state import ServiceInfo, ServiceKind


# ── Hit types ────────────────────────────────────────────────────────────────

@dataclass
class CronHit:
    """A cron-style scheduler annotation / call site detected in source."""
    file:        str
    line:        int
    schedule:    str           # cron expression where directly extractable; "" otherwise
    sdk_label:   str           # "spring.@Scheduled", "node-cron", "celery.beat", …
    snippet:     str = ""


@dataclass
class HandlerHit:
    """A FaaS handler export / definition detected in source."""
    file:        str
    line:        int
    handler:     str           # "module:function" or "file.exports"
    sdk_label:   str           # "aws.lambda.python", "gcp.functions_framework", …
    snippet:     str = ""


@dataclass
class WorkloadShape:
    kind:     Optional[ServiceKind]
    schedule: str = ""
    handler:  str = ""
    reasons:  list[str] = field(default_factory=list)


# ── Cron patterns ────────────────────────────────────────────────────────────
# Each entry: (regex with optional `schedule` capture group, sdk_label,
# schedule_group_idx).  `schedule_group_idx=0` means the cron expression
# is not extractable on the same line (e.g. APScheduler call where the
# trigger is a separate object) — kind is still set to CRON_JOB but
# `schedule` stays empty for operator review.

_CRON_PATTERNS: tuple[tuple[str, str, int], ...] = (
    # Spring: @Scheduled(cron = "0 * * * * *")
    (r"""@Scheduled\s*\(\s*cron\s*=\s*['"]([^'"]+)['"]""",
     "spring.@Scheduled", 1),
    # Spring: @Scheduled(fixedRate = 5000)
    (r"""@Scheduled\s*\(\s*(?:fixedRate|fixedDelay)\s*=""",
     "spring.@Scheduled.fixedRate", 0),
    # NestJS @Cron decorator: @Cron('0 0 * * *')  or @Cron(CronExpression.EVERY_HOUR)
    (r"""@Cron\s*\(\s*['"]([^'"]+)['"]""",
     "nestjs.@Cron", 1),
    (r"""@Cron\s*\(\s*CronExpression\.""",
     "nestjs.@Cron.preset", 0),
    # node-cron / cron.schedule('* * * * *', fn)
    (r"""\bcron\.schedule\s*\(\s*['"]([^'"]+)['"]""",
     "node-cron", 1),
    (r"""new\s+CronJob\s*\(\s*['"]([^'"]+)['"]""",
     "node.CronJob", 1),
    # APScheduler: @scheduled_job('cron', hour=3) / scheduler.add_job(..., 'cron', ...)
    (r"""@scheduled_job\s*\(\s*['"]cron['"]""",
     "apscheduler.@scheduled_job", 0),
    (r"""scheduler\.add_job\s*\([^)]*['"]cron['"]""",
     "apscheduler.add_job", 0),
    (r"""CronTrigger\.from_crontab\s*\(\s*['"]([^'"]+)['"]""",
     "apscheduler.CronTrigger", 1),
    # Celery beat: schedule={'name': {'task': '...', 'schedule': crontab(...)}}
    (r"""\bcrontab\s*\(\s*(?:minute|hour|day_of_week|day_of_month|month_of_year)""",
     "celery.beat.crontab", 0),
    # Hangfire (.NET): RecurringJob.AddOrUpdate(..., Cron.Daily) / Cron.Hourly
    (r"""RecurringJob\.AddOrUpdate\b""",
     "hangfire.RecurringJob", 0),
    # Ruby sidekiq-cron: SidekiqCron::Job.create(name: 'x', cron: '* * * * *', ...)
    (r"""SidekiqCron::Job\.create\b""",
     "sidekiq-cron", 0),
    (r"""['"]cron['"]\s*=>\s*['"]([^'"]+)['"]""",
     "sidekiq-cron.literal", 1),
    # robfig/cron (Go): c.AddFunc("0 30 * * * *", func() {...})
    (r"""\bc\.AddFunc\s*\(\s*['"]([^'"]+)['"]""",
     "go.robfig.cron", 1),
    # GH Actions workflow: on.schedule cron:
    (r"""^\s*-?\s*cron\s*:\s*['"]?([^'"]+?)['"]?\s*$""",
     "github-actions.schedule", 1),
)


# ── Handler patterns ─────────────────────────────────────────────────────────
# Each entry: (regex with `handler` capture, sdk_label, handler_group_idx).
# `handler_group_idx=0` means the handler symbol isn't on the same line
# — we still set kind=FUNCTION but `handler` stays empty.

_HANDLER_PATTERNS: tuple[tuple[str, str, int], ...] = (
    # AWS Lambda Python — def lambda_handler(event, context):
    (r"""def\s+(lambda_handler)\s*\(""",
     "aws.lambda.python", 1),
    # AWS Lambda Python — def handler(event, context):
    (r"""def\s+(handler)\s*\(\s*event\s*,\s*context\s*\)""",
     "aws.lambda.python", 1),
    # AWS Lambda JS — exports.handler =  /  module.exports.handler =
    (r"""(?:module\.)?exports\.(handler)\s*=""",
     "aws.lambda.js", 1),
    # AWS Lambda TS — export const handler =
    (r"""export\s+(?:const|async\s+function|function)\s+(handler)\b""",
     "aws.lambda.ts", 1),
    # GCP Cloud Functions — @functions_framework.http
    (r"""@functions_framework\.(http|cloud_event)""",
     "gcp.functions_framework", 0),
    (r"""from\s+functions_framework\b""",
     "gcp.functions_framework", 0),
    # GCP Cloud Functions JS — functions.http('name', handler)
    (r"""functions\.http\s*\(\s*['"]([^'"]+)['"]""",
     "gcp.functions.http", 1),
    # Azure Functions Python — def main(req: func.HttpRequest) -> func.HttpResponse:
    (r"""def\s+(main)\s*\(\s*req\s*:\s*func\.HttpRequest""",
     "azure.functions.python", 1),
    (r"""async\s+def\s+(main)\s*\(\s*req\s*:\s*func\.HttpRequest""",
     "azure.functions.python", 1),
    # Azure Functions JS — module.exports = async function (context, req) {…}
    (r"""module\.exports\s*=\s*async\s+function\s*\(\s*context\s*,\s*req""",
     "azure.functions.js", 0),
)


# ── Mega-pattern for one-shot sandbox grep ───────────────────────────────────
# Same approach as cloud_sdk_resolver: a coarse ERE wins recall in one
# round-trip; the per-pattern logic re-scans matched lines host-side.

_GREP_TRIGGERS: tuple[str, ...] = (
    # Cron triggers
    r"@Scheduled\(", r"@Cron\(",
    r"\bcron\.schedule\(", r"new\s+CronJob\(",
    r"@scheduled_job\(", r"add_job\(",
    r"CronTrigger\.from_crontab\(",
    r"\bcrontab\(",
    r"RecurringJob\.",
    r"SidekiqCron::Job\.",
    r"['\"]cron['\"]\s*=>",
    r"c\.AddFunc\(",
    r"^\s*-?\s*cron\s*:",
    # Handler triggers
    r"def\s+lambda_handler\(",
    r"def\s+handler\s*\(\s*event",
    r"exports\.handler\s*=",
    r"export\s+(?:const|async\s+function|function)\s+handler\b",
    r"@functions_framework\.",
    r"from\s+functions_framework\b",
    r"functions\.http\(",
    r"def\s+main\s*\(\s*req\s*:\s*func\.HttpRequest",
    r"async\s+def\s+main\s*\(\s*req\s*:\s*func\.HttpRequest",
    r"module\.exports\s*=\s*async\s+function\s*\(\s*context\s*,\s*req",
)


def build_grep_megapattern() -> str:
    """Coarse ERE that matches any line containing any scheduling /
    handler trigger.  Pass to `vcs.grep_repo(...)`."""
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED_CRON = tuple(
    (re.compile(p), label, g) for p, label, g in _CRON_PATTERNS
)
_COMPILED_HANDLER = tuple(
    (re.compile(p), label, g) for p, label, g in _HANDLER_PATTERNS
)


def scan_text(text: str, file: str) -> tuple[list[CronHit], list[HandlerHit]]:
    """Scan a source text line-by-line, returning cron + handler hits."""
    crons: list[CronHit] = []
    handlers: list[HandlerHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        # Code comments — skip.  YAML `cron:` is handled by the explicit
        # pattern which requires `cron:` at line start; comments starting
        # with `# cron:` are filtered here.
        if stripped.startswith(("#", "//", "/*", "*")):
            # Allow YAML list-style `- cron:` lines — they start with `-`.
            if not stripped.startswith(("- cron", "-cron")):
                continue
        # Cron
        for regex, label, g in _COMPILED_CRON:
            m = regex.search(line)
            if not m:
                continue
            sched = ""
            if g and m.lastindex and m.lastindex >= g:
                try:
                    sched = m.group(g) or ""
                except IndexError:
                    sched = ""
            crons.append(CronHit(
                file=file, line=lineno, schedule=sched,
                sdk_label=label, snippet=line[:200],
            ))
        # Handler
        for regex, label, g in _COMPILED_HANDLER:
            m = regex.search(line)
            if not m:
                continue
            sym = ""
            if g and m.lastindex and m.lastindex >= g:
                try:
                    sym = m.group(g) or ""
                except IndexError:
                    sym = ""
            handlers.append(HandlerHit(
                file=file, line=lineno, handler=sym,
                sdk_label=label, snippet=line[:200],
            ))
    return crons, handlers


def scan_grep_lines(lines: Iterable[str]) -> tuple[list[CronHit], list[HandlerHit]]:
    """Re-scan `filepath:lineno:content` strings from the sandbox grep."""
    crons: list[CronHit] = []
    handlers: list[HandlerHit] = []
    for raw in lines:
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        filepath, lineno_s, content = parts
        try:
            base_line = int(lineno_s)
        except ValueError:
            continue
        c, h = scan_text(content, filepath)
        # `scan_text` reports 1-based lineno relative to the input; here
        # the input is a single line, so rebase onto the real lineno.
        for x in c:
            x.line = base_line
            crons.append(x)
        for x in h:
            x.line = base_line
            handlers.append(x)
    return crons, handlers


# ── Config-file signals ─────────────────────────────────────────────────────

def serverless_yml_has_functions(text: str) -> bool:
    """True when a Serverless framework `functions:` block is present."""
    if not text:
        return False
    return re.search(r"^\s*functions\s*:\s*$", text, flags=re.MULTILINE) is not None


def sam_template_has_function(text: str) -> bool:
    """True when an AWS SAM template declares a Serverless::Function."""
    if not text:
        return False
    return "AWS::Serverless::Function" in text


def host_json_is_function_app(text: str) -> bool:
    """True for an Azure Functions `host.json` (key 'version' + bindings)."""
    if not text:
        return False
    return '"version"' in text and ('"extensions"' in text
                                    or '"functionTimeout"' in text
                                    or '"logging"' in text)


def serverless_extract_schedules(text: str) -> list[str]:
    """Return every cron / rate expression declared under serverless.yml
    function events.  Handles both quoted and unquoted forms:
        - schedule: cron(0 12 * * ? *)
        - schedule: rate(5 minutes)
        - schedule: '0 12 * * *'
    """
    if not text:
        return []
    out: list[str] = []
    # Four forms are accepted; each captures into its own group so the
    # one that matched can be picked out cleanly:
    #   - schedule: 'expr'             -> group 1 (single-quoted)
    #   - schedule: "expr"             -> group 2 (double-quoted)
    #   - schedule: cron(...)|rate(...) -> group 3 (unquoted Lambda DSL)
    #   - schedule: someBareWord       -> group 4 (rare; e.g. a YAML alias)
    pat = re.compile(
        r"""schedule\s*:\s*(?:'([^']+)'|"([^"]+)"|((?:cron|rate)\([^)]*\))|([^\s\n]+))"""
    )
    for m in pat.finditer(text):
        val = m.group(1) or m.group(2) or m.group(3) or m.group(4) or ""
        if val:
            out.append(val.strip())
    return out


# ── Filtering hits to a service ──────────────────────────────────────────────

def hits_for_service(
    cron_hits: list[CronHit],
    handler_hits: list[HandlerHit],
    service: ServiceInfo,
) -> tuple[list[CronHit], list[HandlerHit]]:
    """Keep only hits whose file lives under this service's path."""
    path = (service.path or "").replace("\\", "/").strip("/")
    if not path or path == ".":
        # Root-level service — accept everything.  Multi-service
        # repos always have non-root paths, so this is safe.
        return cron_hits, handler_hits
    prefix = path + "/"
    def keep(f: str) -> bool:
        fp = f.replace("\\", "/").lstrip("/")
        return fp.startswith(prefix)
    return (
        [h for h in cron_hits if keep(h.file)],
        [h for h in handler_hits if keep(h.file)],
    )


# ── Main entry point ─────────────────────────────────────────────────────────

def resolve(
    service: ServiceInfo,
    *,
    cron_hits: list[CronHit] = (),
    handler_hits: list[HandlerHit] = (),
    serverless_yml: str = "",
    sam_template: str = "",
    host_json: str = "",
) -> WorkloadShape:
    """Decide the workload kind for one service.

    Precedence:
      1. Explicit FaaS config (host.json / SAM / serverless.yml)
         -> FUNCTION, schedule taken from serverless events if any.
      2. Cron annotations in source -> CRON_JOB.
      3. FaaS handler in source -> FUNCTION.
      4. Service name + start_command heuristics for WORKER /
         BATCH_JOB (already partially handled in agent today).
      5. Otherwise -> kind=None (leave alone).

    The resolver never DOWNGRADES.  When `service.kind` is already
    STATIC_SITE / SSR_APP (set by Track B), the workload-kind result
    is ignored upstream — by convention this resolver is only invoked
    on services still at the default SERVICE kind.
    """
    reasons: list[str] = []

    # ── 1. Explicit FaaS config files ────────────────────────────────────
    if host_json_is_function_app(host_json):
        reasons.append("host.json present -> Azure Functions app")
        # Pick the dominant handler signal if any.
        handler = handler_hits[0].handler if handler_hits else ""
        return WorkloadShape(ServiceKind.FUNCTION, handler=handler, reasons=reasons)

    if sam_template_has_function(sam_template):
        reasons.append("template.yaml declares AWS::Serverless::Function")
        handler = handler_hits[0].handler if handler_hits else ""
        return WorkloadShape(ServiceKind.FUNCTION, handler=handler, reasons=reasons)

    if serverless_yml_has_functions(serverless_yml):
        reasons.append("serverless.yml declares functions:")
        schedules = serverless_extract_schedules(serverless_yml)
        sched = schedules[0] if schedules else ""
        handler = handler_hits[0].handler if handler_hits else ""
        kind = ServiceKind.CRON_JOB if sched else ServiceKind.FUNCTION
        if sched:
            reasons.append(f"serverless schedule: {sched}")
        return WorkloadShape(kind, schedule=sched, handler=handler, reasons=reasons)

    # ── 2. Cron annotations in source ────────────────────────────────────
    if cron_hits:
        # Prefer the first hit with an extractable schedule, fall back
        # to first hit otherwise.
        with_sched = next((h for h in cron_hits if h.schedule), None)
        primary = with_sched or cron_hits[0]
        reasons.append(
            f"cron annotation: {primary.sdk_label}" +
            (f" schedule={primary.schedule}" if primary.schedule else " (schedule literal not on same line)")
        )
        return WorkloadShape(
            ServiceKind.CRON_JOB,
            schedule=primary.schedule,
            reasons=reasons,
        )

    # ── 3. FaaS handlers in source ──────────────────────────────────────
    if handler_hits:
        primary = handler_hits[0]
        reasons.append(f"handler export: {primary.sdk_label} -> {primary.handler or '(unnamed)'}")
        return WorkloadShape(
            ServiceKind.FUNCTION,
            handler=primary.handler,
            reasons=reasons,
        )

    # ── 4. Worker-name heuristics ────────────────────────────────────────
    # Procfile parsing already classifies these as services; rely on the
    # service name + start command to upgrade kind to WORKER.  Keep this
    # heuristic conservative — only mark unambiguous cases.
    name_lc = (service.name or "").lower()
    cmd_lc  = (service.start_command or "").lower()
    name_hit   = any(k in name_lc for k in ("worker", "consumer", "processor"))
    celery_hit = ("celery" in cmd_lc) and (" worker" in cmd_lc)
    sidekiq_hit = "sidekiq" in cmd_lc
    if name_hit or celery_hit or sidekiq_hit:
        reasons.append(f"worker heuristic: name={service.name!r}, cmd={service.start_command!r}")
        return WorkloadShape(ServiceKind.WORKER, reasons=reasons)

    return WorkloadShape(None, reasons=["no scheduling/handler signals"])


# ── Filenames the caller fetches per service ────────────────────────────────

# Best-effort sandbox reads; absent files mean "framework not in use here."
CONFIG_FILES_BY_SERVICE: tuple[str, ...] = (
    "serverless.yml", "serverless.yaml",
    "template.yaml", "template.yml",      # AWS SAM
    "host.json",                          # Azure Functions root
)
