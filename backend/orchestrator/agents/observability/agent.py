"""Observability / deploy stage (post-approval) — Azure, v1 (infra-only).

Applies the generated Terraform against the user's connected Azure subscription,
with remote state in the platform Storage Account, and reports the outcome.

v1 scope (see docs/observability-agent-design.md):
  * INFRA-ONLY: stands up the cluster + DB + networking. It does NOT yet deploy
    the application workloads or expose a public URL, so LIVE means
    "infrastructure provisioned", not "app reachable".
  * GUARDED: a real `terraform apply` only runs when `config.enable_deploy` is
    True. Otherwise it's a plan-only dry run that spends nothing.
  * SELF-CONTAINED FAILURE: a deploy problem is recorded in the DeploymentReport
    (FAILED / ROLLED_BACK) — it never marks the overall pipeline run as failed,
    because the run's IaC deliverables already succeeded.
  * REMEDIATION: a failed apply runs a bounded apply→remediate loop
    (`actions.py`) where an LLM (`prompts.py`), or a deterministic fallback when
    no model is configured, selects retry | rollback | abort from a fixed
    catalogue. The model only *selects*; it never emits commands.
"""
import datetime
import logging
from typing import Any

from backend.orchestrator.agents.base import BaseAgent
from backend.orchestrator.agents.observability import actions, prompts, tools
from backend.shared.schemas.pipeline_state import (
    DeploymentEvent,
    DeploymentReport,
    DeploymentStatus,
    PipelineState,
)
from backend.shared.workspace import get_workspace

logger = logging.getLogger(__name__)

APPLY_TIMEOUT = 1800   # AKS + Postgres can take a while
DESTROY_TIMEOUT = 1800


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _run_coro(coro):
    """Run an async coroutine to completion from sync code, whether or not an
    event loop is already running on this thread.

    The deploy stage executes synchronously inside the pipeline's running event
    loop (`_execute` is async but calls `_deploy` directly), so a bare
    `asyncio.run` here would raise "cannot be called from a running event loop".
    When a loop is already running we run the coroutine in a short-lived worker
    thread with its own loop instead."""
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)        # no loop on this thread — safe to run
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(lambda: asyncio.run(coro)).result()


class ObservabilityAgent(BaseAgent):
    """Applies the approved Terraform (guarded) and reports the deployment."""
    name = "observability"
    description = "Applies the approved Terraform against the user's cloud and reports the deployment."
    required_state_keys = ["iac_output"]

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        run_id = getattr(state, "run_id", "?")
        org_id = (getattr(state, "org_id", "") or "")
        report = DeploymentReport(
            cloud="azure",
            status=DeploymentStatus.PENDING,
            state_backend_ref=tools.state_backend_ref(run_id, org_id),
        )
        events = report.events

        def event(kind: str, detail: str = "") -> None:
            events.append(DeploymentEvent(ts=_now(), kind=kind, detail=detail))

        start = datetime.datetime.now(datetime.UTC)
        try:
            self._deploy(state, report, event, run_id, org_id)
        except Exception as exc:
            # The stage must never crash the run — record and move on.
            logger.error("[observability] run %s — unexpected error: %s", run_id, exc, exc_info=True)
            report.status = DeploymentStatus.FAILED
            report.error = f"observability stage error: {exc}"
            event("aborted", str(exc))
        report.duration_seconds = round(
            (datetime.datetime.now(datetime.UTC) - start).total_seconds(), 1)

        logger.info(
            "[observability] run %s — status=%s applied=%s dry_run=%s resources=%d",
            run_id, report.status.value, report.applied, report.dry_run,
            report.resources_created,
        )
        # Only the report is returned — NOT a run-level status/error — so a
        # deploy failure never flips the pipeline run itself to "failed".
        return {"deployment_report": report}

    # ── core ──────────────────────────────────────────────────────────────────

    def _deploy(self, state, report, event, run_id, org_id) -> None:
        # v1 is Azure-only.
        provider = str(getattr(getattr(state, "cloud_selection", None), "recommended", "") or "").lower()
        if "azur" not in provider and provider != "":
            report.dry_run = True
            report.error = f"v1 deploys Azure only; '{provider}' not yet supported."
            event("dry_run", report.error)
            return

        # The generator wrote a runnable project into the workspace; ensure it.
        workspace = get_workspace(run_id)
        if not self._ensure_terraform_files(state, workspace):
            report.status = DeploymentStatus.FAILED
            report.error = "no Terraform project found to deploy."
            event("aborted", report.error)
            return

        # Remote-state backend is mandatory for a safe (rollback-able) apply.
        backend_tf = tools.build_backend_tf(run_id, org_id)
        if backend_tf is None:
            report.dry_run = True
            report.error = (
                "Remote Terraform state backend not configured "
                "(AZURE_STORAGE_CONNECTION_STRING missing) — refusing to apply "
                "without remote state."
            )
            event("dry_run", report.error)
            return
        (workspace / "backend.tf").write_text(backend_tf, encoding="utf-8")

        # Deploy credentials (user's Azure SP) — required for both apply AND a
        # real plan (the azurerm provider authenticates either way).
        creds, reason = tools.resolve_azure_credentials(state)
        enable = bool(getattr(getattr(state, "config", None), "enable_deploy", False))
        if creds is None:
            report.dry_run = True
            report.error = reason
            event("dry_run", reason)
            return

        env = tools.build_apply_env(creds)
        logger.info("[observability] run %s — credentials via %s; enable_deploy=%s",
                    run_id, creds.source, enable)

        init = tools.tf_init(str(workspace), env)
        if not init.ok:
            report.status = DeploymentStatus.FAILED
            report.error = f"terraform init failed: {init.tail}"
            event("aborted", "terraform init failed")
            return

        # ── DRY RUN (default, guard off): plan only, spend nothing ───────────
        if not enable:
            plan = tools.tf_plan(str(workspace), env)
            report.dry_run = True
            report.status = DeploymentStatus.PENDING
            if plan.ok:
                event("dry_run", "terraform plan succeeded — apply is gated behind enable_deploy.")
            else:
                report.error = f"terraform plan failed: {plan.tail}"
                event("dry_run", "terraform plan failed.")
            return

        # ── REAL APPLY (guard on) — bounded apply→remediate loop ─────────────
        report.status = DeploymentStatus.DEPLOYING
        ctx = actions.RemediationContext(
            workspace=str(workspace), env=env, report=report, event=event, run_id=run_id)
        llm_call = self._build_llm_call()       # None → deterministic remediation
        self._apply_loop(ctx, llm_call)

        if report.status == DeploymentStatus.LIVE:
            # Phases B–D: make the app reachable (build images → deploy
            # workloads → expose). Best-effort — infra stays LIVE regardless.
            self._deploy_app(state, report, event, run_id, org_id, creds)

    def _apply_loop(self, ctx, llm_call) -> None:
        """Guarded apply → observe → remediate loop (design doc §4). Bounded by
        MAX_APPLY_ATTEMPTS / MAX_REMEDIATIONS; on each failure an LLM (or the
        deterministic fallback) selects retry | rollback | abort from the fixed
        catalogue in `actions.py`. Never raises."""
        report = ctx.report
        remediations = 0
        for attempt in range(1, actions.MAX_APPLY_ATTEMPTS + 1):
            ap = actions.retry_apply(ctx, attempt=attempt, timeout=APPLY_TIMEOUT)
            if ap.ok:
                actions.record_success(ctx)
                return

            report.applied = True
            report.error = f"terraform apply failed: {ap.tail}"
            ctx.event("apply_failed", f"terraform apply failed (attempt {attempt})")

            if remediations >= actions.MAX_REMEDIATIONS:
                actions.rollback(ctx, timeout=DESTROY_TIMEOUT)
                return
            remediations += 1

            decision = _run_coro(prompts.decide_remediation(
                error=ap.tail, attempt=attempt,
                max_attempts=actions.MAX_APPLY_ATTEMPTS, llm_call=llm_call,
            ))
            ctx.event(
                "remediation",
                f"{decision['action']} ({decision.get('source', '?')}): {decision['reason']}",
            )

            if decision["action"] == "retry" and attempt < actions.MAX_APPLY_ATTEMPTS:
                continue                       # loop runs the retry apply
            if decision["action"] == "abort":
                actions.abort(ctx, report.error or "deployment aborted")
                return
            # rollback (explicit, or retry with no attempts left)
            actions.rollback(ctx, timeout=DESTROY_TIMEOUT)
            return

        # Loop fell through without a successful apply → ensure we don't leave
        # partial infra standing.
        if report.status not in (DeploymentStatus.ROLLED_BACK, DeploymentStatus.FAILED):
            actions.rollback(ctx, timeout=DESTROY_TIMEOUT)

    def _build_llm_call(self):
        """Return an async `(system, user) -> str` LLM callable for remediation
        reasoning, or None when no Groq key is configured (the loop then uses the
        deterministic fallback). Failure-tolerant: any wiring problem degrades to
        None rather than breaking the deploy."""
        try:
            from backend.shared.config import settings
            keys = [k for k in (
                getattr(settings, "GROQ_API_KEY_1", ""),
                getattr(settings, "GROQ_API_KEY_2", ""),
                getattr(settings, "GROQ_API_KEY_3", ""),
            ) if k]
            if not keys:
                return None
            from langchain_groq import ChatGroq
            from backend.orchestrator.agents.iac_generator.agent import call_llm
            llm = ChatGroq(api_key=keys[0], model="llama-3.3-70b-versatile", temperature=0.0)

            async def _call(system_prompt: str, user_prompt: str) -> str:
                return await call_llm(llm, system_prompt, user_prompt)

            return _call
        except Exception as exc:
            logger.info("[observability] remediation LLM unavailable: %s", exc)
            return None

    def _deploy_app(self, state, report, event, run_id, org_id, creds) -> None:
        """Phases B–D — build images, deploy workloads, expose + probe. Wholly
        best-effort: any failure is recorded on the report but never changes the
        (valid) infra status."""
        try:
            iac = getattr(state, "iac_output", None)
            manifests = dict(getattr(iac, "k8s_manifests", None) or {}) if iac else {}
            dockerfiles = dict(getattr(iac, "dockerfiles", None) or {}) if iac else {}
            arep = getattr(state, "architecture_report", None)
            services = [
                {"name": getattr(s, "name", ""), "path": getattr(s, "path", "")}
                for s in (getattr(arep, "services", None) or [])
            ]
            from backend.api.services.vcs_credentials import resolve_github_token
            token = resolve_github_token(
                getattr(state, "user_id", "") or "",
                getattr(state, "org_id", "") or "",
                getattr(getattr(state, "config", None), "github_token_ref", "") or "",
            )
            # Live DB connection (host is a plain output; password / connection
            # string are read raw since they're filtered from report.outputs).
            from backend.shared.workspace import get_workspace
            _ws = str(get_workspace(run_id))
            _env = tools.build_apply_env(creds)
            outs = dict(report.outputs or {})
            # The Static Web Apps deploy token is sensitive → filtered from
            # report.outputs; read it raw so the PaaS frontend deploy can use it.
            if outs.get("static_web_app_name"):
                _tok = tools.tf_output_raw(_ws, _env, "static_web_app_api_key")
                if _tok:
                    outs["static_web_app_api_key"] = _tok
            db_env = {
                "host": str(outs.get("db_fqdn", "") or ""),
                "port": "5432",
                "user": str(outs.get("db_username", "")
                            or tools.tf_output_raw(_ws, _env, "db_username")),
                "dbname": str(outs.get("db_name", "") or "postgres"),
                "password": tools.tf_output_raw(_ws, _env, "db_password"),
                "url": tools.tf_output_raw(_ws, _env, "db_connection_string"),
            }
            # Operator-supplied connection strings for EXTERNAL dependencies.
            # Vault-backed (durable): resolve the refs persisted on the report.
            # Plus any that fell back to the process-local registry (no vault).
            external_secrets: dict[str, str] = {}
            refs = dict(getattr(arep, "external_secret_refs", None) or {}) if arep else {}
            if refs:
                from backend.api.services.vcs_credentials import resolve_external_secrets
                external_secrets.update(resolve_external_secrets(
                    getattr(state, "user_id", "") or "",
                    getattr(state, "org_id", "") or "", refs,
                ))
            from backend.shared.secrets_registry import get_external_secrets
            for k, v in get_external_secrets(run_id).items():
                external_secrets.setdefault(k, v)

            from backend.orchestrator.agents.observability import deploy
            result = deploy.deploy_app(
                run_id=run_id,
                repo_url=getattr(state, "repo_url", "") or "",
                github_token=token,
                outputs=outs,
                services=services,
                dockerfiles=dockerfiles,
                k8s_manifests=manifests,
                arm_env=creds.env,
                event=event,
                db_env=db_env,
                external_secrets=external_secrets,
            )
            report.app_deployed = bool(result.get("app_deployed"))
            report.app_reachable = bool(result.get("app_reachable"))
            report.app_url = str(result.get("app_url") or "")
            report.images_pushed = list(result.get("images_pushed") or [])
            report.app_deploy_error = result.get("app_deploy_error")
            report.health_snapshot = dict(result.get("health_snapshot") or {})
        except Exception as exc:
            logger.error("[observability] run %s — app-deploy crashed: %s",
                         run_id, exc, exc_info=True)
            report.app_deploy_error = f"app-deploy error: {exc}"

    # ── helpers ───────────────────────────────────────────────────────────────

    def _ensure_terraform_files(self, state, workspace) -> bool:
        """The iac_generator writes the project to the workspace already; if it's
        missing (e.g. a resumed run on a fresh box), rehydrate from iac_output.
        Returns True when a non-empty .tf project is present."""
        if any(workspace.glob("*.tf")):
            return True
        iac = getattr(state, "iac_output", None)
        files = dict(getattr(iac, "terraform_files", None) or {}) if iac else {}
        if not files and iac and getattr(iac, "terraform_script", ""):
            files = {"main.tf": iac.terraform_script}
        for name, content in files.items():
            (workspace / name).write_text(content or "", encoding="utf-8")
        return bool(files)


# ── Standalone self-test ──────────────────────────────────────────────────────
# Exercises the real deploy loop WITHOUT the rest of the pipeline.  By default
# it uses a TRIVIAL, FREE Azure project (just a resource group) so the full
# init → apply → state → outputs → rollback machinery can be tested end-to-end
# against real Azure for ~nothing.
#
#   # safe default — plan-only dry run, creates nothing:
#   python -m backend.orchestrator.agents.observability.agent
#
#   # real apply of a single resource group, then auto-destroy it:
#   python -m backend.orchestrator.agents.observability.agent --apply --destroy-after
#
# Credentials: a connected Azure CloudAccount, or ARM_CLIENT_ID / ARM_CLIENT_SECRET
# / ARM_TENANT_ID / ARM_SUBSCRIPTION_ID in the env. Remote state needs
# AZURE_STORAGE_CONNECTION_STRING (the platform storage account).

# A complete, apply-able Azure project that creates ONLY a resource group
# (free, ~seconds). Mirrors what the iac_generator would emit: versions.tf +
# provider.tf authored here; the agent injects backend.tf.
_SELFTEST_PROJECT: dict[str, str] = {
    "versions.tf": (
        "terraform {\n"
        '  required_version = ">= 1.5.0"\n'
        "  required_providers {\n"
        '    azurerm = {\n      source  = "hashicorp/azurerm"\n      version = "~> 3.0"\n    }\n'
        '    random  = {\n      source  = "hashicorp/random"\n      version = "~> 3.0"\n    }\n'
        "  }\n}\n"
    ),
    "provider.tf": 'provider "azurerm" {\n  features {}\n}\n',
    "variables.tf": (
        'variable "region" {\n  type    = string\n  default = "eastus"\n}\n'
    ),
    "main.tf": (
        'resource "random_id" "suffix" {\n  byte_length = 4\n}\n\n'
        'resource "azurerm_resource_group" "selftest" {\n'
        '  name     = "nephelix-obs-selftest-${random_id.suffix.hex}"\n'
        "  location = var.region\n"
        "  tags = {\n    purpose = \"nephelix-observability-selftest\"\n  }\n"
        "}\n\n"
        'output "resource_group_name" {\n  value = azurerm_resource_group.selftest.name\n}\n'
        'output "location" {\n  value = azurerm_resource_group.selftest.location\n}\n'
    ),
}

# A minimal but REAL AKS + ACR project for exercising phases B–D (app
# reachability). Heavier + slower than the resource-group test (AKS takes
# several minutes and costs real money) — only used with --app-deploy. Emits the
# same outputs the recipe does (cluster_name / resource_group_name / acr_name /
# acr_login_server) that deploy.py consumes.
_SELFTEST_AKS_PROJECT: dict[str, str] = {
    "versions.tf": _SELFTEST_PROJECT["versions.tf"],
    "provider.tf": _SELFTEST_PROJECT["provider.tf"],
    "variables.tf": _SELFTEST_PROJECT["variables.tf"],
    "main.tf": (
        'resource "random_id" "suffix" {\n  byte_length = 4\n}\n\n'
        'resource "azurerm_resource_group" "rg" {\n'
        '  name     = "nephelix-appdeploy-${random_id.suffix.hex}"\n'
        "  location = var.region\n}\n\n"
        'resource "azurerm_container_registry" "acr" {\n'
        '  name                = "acr${random_id.suffix.hex}"\n'
        "  resource_group_name = azurerm_resource_group.rg.name\n"
        "  location            = azurerm_resource_group.rg.location\n"
        '  sku                 = "Standard"\n'  # free-tier benefit is a Standard registry
        "  admin_enabled       = false\n}\n\n"
        'resource "azurerm_kubernetes_cluster" "aks" {\n'
        '  name                = "nephelix-aks-${random_id.suffix.hex}"\n'
        "  location            = azurerm_resource_group.rg.location\n"
        "  resource_group_name = azurerm_resource_group.rg.name\n"
        '  dns_prefix          = "nephelix${random_id.suffix.hex}"\n'
        "  default_node_pool {\n"
        '    name       = "default"\n    node_count = 1\n    vm_size    = "Standard_B2s"\n  }\n'
        "  identity {\n    type = \"SystemAssigned\"\n  }\n}\n\n"
        'output "cluster_name" {\n  value = azurerm_kubernetes_cluster.aks.name\n}\n'
        'output "resource_group_name" {\n  value = azurerm_resource_group.rg.name\n}\n'
        'output "acr_name" {\n  value = azurerm_container_registry.acr.name\n}\n'
        'output "acr_login_server" {\n  value = azurerm_container_registry.acr.login_server\n}\n'
    ),
}

# A trivial, source-free web image (nginx-unprivileged serves on :8080) +
# manifests, so phases B–D have something to build/deploy/expose. The Dockerfile
# needs no app source, so the build works regardless of the cloned repo.
_SELFTEST_APP_DOCKERFILES: dict[str, str] = {
    "web": "FROM nginxinc/nginx-unprivileged:1.27-alpine\n",
}
_SELFTEST_APP_MANIFESTS: dict[str, str] = {
    "app.yaml": (
        "apiVersion: apps/v1\nkind: Deployment\n"
        "metadata:\n  name: web\nspec:\n  replicas: 1\n"
        "  selector:\n    matchLabels:\n      app: web\n"
        "  template:\n    metadata:\n      labels:\n        app: web\n"
        "    spec:\n      containers:\n      - name: web\n"
        "        image: web:latest\n"
        "        ports:\n        - containerPort: 8080\n"
        "---\n"
        "apiVersion: v1\nkind: Service\n"
        "metadata:\n  name: web\nspec:\n  type: ClusterIP\n"
        "  selector:\n    app: web\n"
        "  ports:\n  - port: 80\n    targetPort: 8080\n"
        "---\n"
        "apiVersion: networking.k8s.io/v1\nkind: Ingress\n"
        "metadata:\n  name: app-ingress\nspec:\n  rules:\n"
        "  - http:\n      paths:\n      - path: /\n        pathType: Prefix\n"
        "        backend:\n          service:\n            name: web\n"
        "            port:\n              number: 80\n"
    ),
}


def _selftest_main() -> int:
    import argparse
    import asyncio
    import uuid as _uuid

    from backend.shared.schemas.pipeline_state import (
        CloudProvider, CloudSelection, IaCOutput, PipelineConfig, PipelineState,
    )
    from backend.shared.workspace import get_workspace

    ap = argparse.ArgumentParser(description="Observability agent self-test (Azure)")
    ap.add_argument("--apply", action="store_true",
                    help="perform a REAL terraform apply (creates a resource group). "
                         "Default is a plan-only dry run.")
    ap.add_argument("--destroy-after", action="store_true",
                    help="after a successful --apply, destroy the created resources "
                         "(leave-no-trace).")
    ap.add_argument("--region", default="swedencentral",
                    help="Azure region (default swedencentral). Must be allowed by "
                         "your subscription's region policy.")
    ap.add_argument("--run-id", default=f"obs-selftest-{_uuid.uuid4().hex[:8]}")
    ap.add_argument("--app-deploy", action="store_true",
                    help="exercise phases B–D: stand up a REAL AKS + ACR cluster and "
                         "build/deploy/expose a trivial web app. Implies --apply. "
                         "SLOW (~15–20 min) and costs real money — use --destroy-after.")
    ap.add_argument("--repo", default="https://github.com/octocat/Hello-World",
                    help="repo cloned as the build context for --app-deploy (the test "
                         "Dockerfile is source-free, so any small public repo works).")
    ap.add_argument("--node-sku", default="Standard_B2s_v2",
                    help="AKS node VM size for --app-deploy (default Standard_B2s_v2 — "
                         "2 vCPU / 8 GiB burstable; AKS requires a system node pool with "
                         ">=2 cores and >=4 GB, so the free 1-GiB B-series can't be used. "
                         "Billable but tiny for the test. Must be available + within "
                         "quota in --region.")
    args = ap.parse_args()

    app_mode = args.app_deploy
    do_apply = args.apply or app_mode          # --app-deploy implies a real apply
    project = _SELFTEST_AKS_PROJECT if app_mode else _SELFTEST_PROJECT

    # The project's variables.tf hardcodes the region default; bake the chosen
    # region in (the agent applies without -var). The real pipeline does the
    # same via _variables_tf(config).
    project = dict(project)
    project["variables.tf"] = (
        f'variable "region" {{\n  type    = string\n  default = "{args.region}"\n}}\n'
    )
    if app_mode:
        # Use the requested node SKU (the hardcoded Standard_B2s may be
        # unavailable / out of quota in some regions).
        project["main.tf"] = project["main.tf"].replace(
            '"Standard_B2s"', f'"{args.node_sku}"')

    run_id = args.run_id
    workspace = get_workspace(run_id)
    # Always write a FRESH project so the test is deterministic.
    for name, content in project.items():
        (workspace / name).write_text(content, encoding="utf-8")

    iac = IaCOutput(terraform_files=dict(project))
    if app_mode:
        iac.dockerfiles = dict(_SELFTEST_APP_DOCKERFILES)
        iac.k8s_manifests = dict(_SELFTEST_APP_MANIFESTS)

    state = PipelineState(
        run_id=run_id,
        user_id="selftest",
        repo_url=args.repo if app_mode else "https://example.invalid/selftest",
        config=PipelineConfig(enable_deploy=do_apply, cloud_region=args.region),
        cloud_selection=CloudSelection(recommended=CloudProvider.AZURE),
        iac_output=iac,
    )

    print(f"[selftest] run_id={run_id}  workspace={workspace}")
    if app_mode:
        print("[selftest] mode=APP DEPLOY (AKS + ACR + build/deploy/expose)")
        print("[selftest] ⚠ creates a REAL AKS cluster — slow (~15–20 min) and billable.")
        print(f"[selftest] build context repo: {args.repo}")
    else:
        print(f"[selftest] mode={'REAL APPLY' if do_apply else 'DRY RUN (plan only)'}")
        if do_apply:
            print("[selftest] this will create a real (free) Azure resource group.")

    out = asyncio.run(ObservabilityAgent().run(state))
    report = out.get("deployment_report")
    if report is None:
        print("[selftest] no deployment_report returned")
        return 1

    print("\n===== DeploymentReport =====")
    print(f"  status            : {report.status.value}")
    print(f"  cloud             : {report.cloud}")
    print(f"  applied           : {report.applied}")
    print(f"  dry_run           : {report.dry_run}")
    print(f"  health_passed     : {report.health_passed}")
    print(f"  resources_created : {report.resources_created}")
    print(f"  duration_seconds  : {report.duration_seconds}")
    print(f"  state_backend_ref : {report.state_backend_ref}")
    if report.outputs:
        print("  outputs:")
        for k, v in report.outputs.items():
            print(f"    - {k} = {v}")
    if report.remediations:
        print(f"  remediations      : {report.remediations}")
    if report.error:
        print(f"  error             : {report.error}")
    if app_mode or report.app_deployed or report.app_url:
        print("  ── app reachability ──")
        print(f"  app_deployed      : {report.app_deployed}")
        print(f"  app_reachable     : {report.app_reachable}")
        print(f"  app_url           : {report.app_url or '(none)'}")
        print(f"  images_pushed     : {report.images_pushed}")
        if report.app_deploy_error:
            print(f"  app_deploy_error  : {report.app_deploy_error}")
    print("  events:")
    for e in report.events:
        print(f"    [{e.ts[11:19]}] {e.kind}: {e.detail}")
    print("============================\n")
    if report.app_reachable:
        print(f"[selftest] ✅ app is reachable at {report.app_url}")

    # Optional leave-no-trace teardown after a successful real apply.
    if do_apply and args.destroy_after and report.applied and report.resources_created:
        print("[selftest] --destroy-after: tearing down created resources …")
        creds, reason = tools.resolve_azure_credentials(state)
        if creds is None:
            print(f"[selftest] cannot destroy — {reason}")
            return 1
        env = tools.build_apply_env(creds)
        dest = tools.tf_destroy(str(workspace), env, timeout=DESTROY_TIMEOUT)
        print(f"[selftest] destroy {'OK' if dest.ok else 'FAILED'}")
        if not dest.ok:
            print(dest.tail)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest_main())
