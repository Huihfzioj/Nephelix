from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Any, Optional

from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.finops import IaCCostEstimate
from backend.shared.schemas.pipeline_state import PipelineState

logger = logging.getLogger(__name__)


class FinOpsAgent(BaseAgent):
    name        = "finops"
    description = "Estimates the cost of the generated infrastructure and fetches post-deployment cloud cost data."

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        result: dict[str, Any] = {}

        # ── Pre-deployment estimate of the generated Terraform (Infracost) ──
        # The PRIMARY output of this node now that it runs BEFORE the approval
        # gate: it prices the HCL the iac_generator produced, independent of
        # any connected cloud account, so the developer sees the projected
        # monthly cost when deciding whether to deploy.
        iac_estimate = await self._estimate_generated_iac(state)
        if iac_estimate is not None:
            result["iac_cost_estimate"] = iac_estimate

        # ── Post-deployment billing context (best-effort) ──────────────────
        # Optional: current spend on the user's connected accounts. This must
        # NEVER fail the node — a bad/non-UUID user_id or missing DB just
        # yields no reports, and the IaC estimate above is still returned.
        result["finops_reports"] = await self._fetch_account_reports(state)
        return result

    async def _fetch_account_reports(self, state: PipelineState) -> list[dict[str, Any]]:
        """Generate post-deployment cost reports for the user's active cloud
        accounts. Returns [] on any error (no accounts, non-UUID user_id,
        DB/vault unavailable) — billing context is advisory, not required."""
        try:
            user_uuid = uuid.UUID(str(state.user_id))
        except (ValueError, TypeError):
            logger.info("[finops] user_id %r is not a UUID; skipping account "
                        "billing reports", state.user_id)
            return []

        try:
            from backend.api.core.vault import VaultManager
            from backend.api.db.session import SessionLocal
            from backend.api.models.cloud import CloudAccount, CloudAccountStatus
            from backend.finops.service import FinOpsService
        except Exception as exc:
            logger.info("[finops] billing deps unavailable; skipping reports: %s", exc)
            return []

        subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "")
        resource_group  = os.environ.get("VAULT_RESOURCE_GROUP", "nephelix-vaults-rg")
        location        = os.environ.get("AZURE_LOCATION", "eastus")

        db = SessionLocal()
        try:
            vault = VaultManager(subscription_id, resource_group, location)
            svc   = FinOpsService(vault=vault, db=db)
            accounts = (
                db.query(CloudAccount)
                .filter(
                    CloudAccount.user_id == user_uuid,
                    CloudAccount.status  == CloudAccountStatus.active,
                )
                .all()
            )
            if not accounts:
                logger.info("[finops] no active cloud accounts for user %s", state.user_id)
                return []

            reports = []
            for account in accounts:
                logger.info("[finops] generating report for account %s (%s)",
                            account.alias, account.cloud_type.value)
                reports.append(svc.generate_report(account.id).model_dump())
            return reports
        except Exception as exc:
            logger.warning("[finops] account billing reports failed (non-fatal): %s", exc)
            return []
        finally:
            db.close()

    async def _estimate_generated_iac(
        self, state: PipelineState
    ) -> Optional[IaCCostEstimate]:
        """Run Infracost over the Terraform the pipeline generated.

        Layers four FinOps features on top of the raw breakdown:
          * usage-file accuracy   — scale tier derived from workload signals
          * run-over-run diff      — vs a per-repo cached baseline
          * budget guardrail       — vs `config.monthly_budget_usd`
          * markdown report        — for the PR / frontend

        Returns None when there is no Terraform to price; otherwise an
        `IaCCostEstimate` (which may carry `available=False` + an `error`
        explaining why no number could be produced). Never raises — a cost
        estimate must not be able to fail the FinOps node.
        """
        iac = state.iac_output
        terraform_files = dict(getattr(iac, "terraform_files", None) or {}) if iac else {}
        if not terraform_files and iac and getattr(iac, "terraform_script", ""):
            # Single-file consumers only populate the concatenated script.
            terraform_files = {"main.tf": iac.terraform_script}

        if not terraform_files:
            logger.info("[finops] no generated Terraform to estimate; skipping Infracost")
            return None

        try:
            from backend.finops.iac_cost import (
                estimate_terraform_cost,
                generate_usage_yaml,
            )
            from backend.shared.config import settings

            tier        = self._usage_tier(state)
            usage_yaml  = generate_usage_yaml(tier)
            baseline    = self._baseline_path(state, settings)
            budget_usd  = getattr(state.config, "monthly_budget_usd", None)

            estimate = await asyncio.to_thread(
                estimate_terraform_cost,
                terraform_files,
                binary_path=getattr(settings, "INFRACOST_BINARY_PATH", None),
                api_key=getattr(settings, "INFRACOST_API_KEY", None),
                pricing_endpoint=getattr(settings, "INFRACOST_PRICING_API_ENDPOINT", None),
                usage_yaml=usage_yaml,
                usage_profile=tier if usage_yaml else "",
                compare_to_path=baseline,
                save_baseline_path=baseline,
                budget_usd=budget_usd,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("[finops] IaC cost estimation failed: %s", exc)
            return IaCCostEstimate(available=False, error=str(exc))

        if estimate is not None and estimate.available:
            delta = ""
            if estimate.has_diff and estimate.diff_monthly_cost_usd is not None:
                delta = f" (Δ {estimate.diff_monthly_cost_usd:+.2f} vs last run)"
            budget = " — OVER BUDGET" if estimate.over_budget else ""
            recs = ""
            if estimate.recommendations:
                recs = (f"; {len(estimate.recommendations)} recommendation(s), "
                        f"~{estimate.estimated_savings_usd:.2f} {estimate.currency}/mo savings")
            logger.info(
                "[finops] estimated generated infra: %.2f %s/mo across %d resource(s)%s%s%s",
                estimate.total_monthly_cost_usd, estimate.currency,
                len(estimate.resources), delta, budget, recs,
            )
        return estimate

    @staticmethod
    def _usage_tier(state: PipelineState) -> str:
        """Pick a usage scale tier from the architecture report's workload
        signals (peak QPS summed across services), falling back to the
        configured node size, then "medium"."""
        report = state.architecture_report
        profiles = getattr(report, "services_workload_profiles", None) or [] if report else []
        total_qps = sum(getattr(p, "estimated_qps", 0.0) or 0.0 for p in profiles)
        if total_qps > 0:
            if total_qps < 20:
                return "small"
            if total_qps < 500:
                return "medium"
            return "large"
        # Fall back to the operator-chosen node size when no QPS is known.
        node_size = getattr(getattr(state, "config", None), "node_size", None)
        return getattr(node_size, "value", node_size) or "medium"

    @staticmethod
    def _baseline_path(state: PipelineState, settings) -> str:
        """Stable per-repo path for the cached cost baseline (run-over-run diff)."""
        import hashlib
        import tempfile

        base_dir = getattr(settings, "INFRACOST_BASELINE_DIR", None) \
            or os.path.join(tempfile.gettempdir(), "nephelix-infracost-baselines")
        key = hashlib.sha256((state.repo_url or state.run_id).encode()).hexdigest()[:16]
        return os.path.join(base_dir, f"{key}.json")


if __name__ == "__main__":
    # Smoke-test the generated-Terraform FinOps features in isolation
    # (no DB / cloud accounts).  Run with:
    #   python -m backend.orchestrator.agents.finops.agent
    import json
    import os as _os
    import sys as _sys
    import tempfile

    # Emojis/arrows in the markdown report need a UTF-8 console on Windows.
    try:
        _sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    from backend.finops.iac_cost import estimate_terraform_cost, generate_usage_yaml
    from backend.shared.config import settings

    SAMPLE_TF = """
provider "aws" {
  region = "us-east-1"
}

resource "aws_instance" "web" {
  ami           = "ami-0c55b159cbfafe1f0"
  instance_type = "t2.medium"   # previous-gen → triggers a recommendation
}

resource "aws_ebs_volume" "data" {
  availability_zone = "us-east-1a"
  size              = 100
  type              = "gp2"      # gp2 → gp3 recommendation
}

resource "aws_lambda_function" "worker" {
  function_name = "worker"
  runtime       = "python3.12"
  handler       = "main.handler"
  filename      = "worker.zip"
  role          = "arn:aws:iam::123456789012:role/lambda"
  memory_size   = 512
}
"""

    print("== Infracost IaC FinOps smoke test ==")
    print(f"INFRACOST_BINARY_PATH         : {settings.INFRACOST_BINARY_PATH or '(unset → PATH lookup)'}")
    print(f"INFRACOST_API_KEY set         : {bool(settings.INFRACOST_API_KEY)}")
    print(f"INFRACOST_PRICING_API_ENDPOINT: {settings.INFRACOST_PRICING_API_ENDPOINT or '(unset)'}")
    print("-" * 60)

    # Fresh baseline path so the diff feature is exercised on the 2nd call.
    baseline = _os.path.join(tempfile.gettempdir(), "nephelix-infracost-smoketest.json")
    if _os.path.exists(baseline):
        _os.remove(baseline)

    common = dict(
        binary_path=settings.INFRACOST_BINARY_PATH,
        api_key=settings.INFRACOST_API_KEY,
        pricing_endpoint=settings.INFRACOST_PRICING_API_ENDPOINT,
        usage_yaml=generate_usage_yaml("medium"),  # usage-file accuracy
        usage_profile="medium",
        budget_usd=20.0,                            # budget guardrail (low, to trip it)
        save_baseline_path=baseline,
    )

    def _show(label, est):
        print(f"\n----- {label} -----")
        if est is None:
            print("RESULT: None (no Terraform to estimate)")
            return
        if not est.available:
            print(f"RESULT: estimation UNAVAILABLE → {est.error}")
            print("Set INFRACOST_BINARY_PATH and INFRACOST_API_KEY to enable it.")
            return
        print(f"RESULT: OK — {est.total_monthly_cost_usd:.2f} {est.currency}/month "
              f"(usage tier: {est.usage_profile or 'none'})")
        if est.has_diff:
            print(f"  diff vs baseline  : {est.diff_monthly_cost_usd:+.2f} "
                  f"(past {est.past_monthly_cost_usd})")
        else:
            print("  diff vs baseline  : (no baseline yet — saved for next run)")
        if est.budget_usd:
            status = f"OVER by {est.budget_overage_usd:.2f}" if est.over_budget else "within budget"
            print(f"  budget guardrail  : {est.budget_usd:.2f}/mo → {status}")
        print(f"  top cost drivers  :")
        for r in est.top_cost_drivers:
            print(f"    - {r.name:<28} {r.monthly_cost_usd:>10.2f} {est.currency}/mo")
        if est.recommendations:
            print(f"  recommendations   : {len(est.recommendations)} "
                  f"(est. savings up to {est.estimated_savings_usd:.2f} {est.currency}/mo)")
            for rec in est.recommendations:
                sv = f" ~{rec.estimated_savings_usd:.2f}/mo" if rec.estimated_savings_usd else ""
                print(f"    - [{rec.id}] {rec.title}{sv}")
        print("\n  --- markdown report ---")
        print("\n".join("  " + ln for ln in est.summary_markdown.splitlines()))

    # First run establishes the baseline (no diff). Second run diffs against it
    # after we shrink the volume, so the delta is visible.
    est1 = estimate_terraform_cost({"main.tf": SAMPLE_TF}, **common)
    _show("run 1 (establishes baseline)", est1)

    SAMPLE_TF_SMALLER = SAMPLE_TF.replace("size              = 100", "size              = 20")
    est2 = estimate_terraform_cost(
        {"main.tf": SAMPLE_TF_SMALLER}, **{**common, "compare_to_path": baseline},
    )
    _show("run 2 (diff vs baseline, smaller volume)", est2)

    if est2 and est2.available:
        print("\nFull estimate JSON (run 2):")
        print(json.dumps(est2.model_dump(), indent=2, default=str))
