"""Tear down a previously-deployed run's infrastructure (Azure, v1).

The Terraform remote state persists in the platform Storage Account, so a
deployment can be destroyed long after its pipeline finished — even on a fresh
server. We reconstruct the .tf project from the persisted artifacts, point it at
the SAME remote state, and run `terraform destroy`.

Reuses the observability agent's primitives (creds, backend.tf, init/destroy)
so deploy and teardown stay perfectly consistent.
"""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from backend.orchestrator.agents.observability import tools

logger = logging.getLogger(__name__)


def _collect_terraform_files(run_id: str) -> dict[str, str]:
    """{filename: content} of the run's Terraform project (no path prefix).

    Prefers the blob artifact store (durable across restarts); falls back to the
    checkpointed `iac_output` when blob isn't configured.
    """
    # 1. Blob artifacts → terraform/<name>
    try:
        from backend.api.services.azure_blob_service import blob_service
        flat = blob_service.download_run_artifacts(run_id) or {}
        tf = {
            k.split("/", 1)[1]: v
            for k, v in flat.items()
            if k.replace("\\", "/").startswith("terraform/")
        }
        if tf:
            return tf
    except Exception as exc:
        logger.info("[teardown] blob artifact collect failed: %s", exc)

    # 2. Checkpoint state → iac_output.terraform_files
    try:
        import asyncio

        from backend.orchestrator.pipeline.graph import (
            build_pipeline, get_checkpointer, pipeline_config,
        )

        async def _from_checkpoint() -> dict[str, str]:
            cp = await get_checkpointer()
            graph = build_pipeline(cp)
            snap = await graph.aget_state(pipeline_config(run_id))
            vals = snap.values or {}
            iac = vals.get("iac_output") if isinstance(vals, dict) \
                else getattr(vals, "iac_output", None)
            files = dict(getattr(iac, "terraform_files", None) or {}) if iac else {}
            if not files and iac and getattr(iac, "terraform_script", ""):
                files = {"main.tf": iac.terraform_script}
            return files

        # We're called from a sync context (background task) — run the coro.
        try:
            return asyncio.run(_from_checkpoint())
        except RuntimeError:
            # Already inside a loop — make a private one.
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(_from_checkpoint())
            finally:
                loop.close()
    except Exception as exc:
        logger.info("[teardown] checkpoint collect failed: %s", exc)
    return {}


def _collect_external_secret_refs(run_id: str) -> dict[str, str]:
    """{env_var: vault_secret_name} for the run's external dependencies, read
    from the checkpointed architecture_report. Empty on any failure."""
    try:
        import asyncio

        from backend.orchestrator.pipeline.graph import (
            build_pipeline, get_checkpointer, pipeline_config,
        )

        async def _read() -> dict[str, str]:
            cp = await get_checkpointer()
            graph = build_pipeline(cp)
            snap = await graph.aget_state(pipeline_config(run_id))
            vals = snap.values or {}
            rep = vals.get("architecture_report") if isinstance(vals, dict) \
                else getattr(vals, "architecture_report", None)
            return dict(getattr(rep, "external_secret_refs", None) or {}) if rep else {}

        try:
            return asyncio.run(_read())
        except RuntimeError:
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(_read())
            finally:
                loop.close()
    except Exception:
        return {}


def teardown_deployment(run_id: str, user_id: str = "", org_id: str = "") -> dict:
    """Destroy a deployed run's infrastructure. Synchronous (run in a
    background task). Returns {ok, error, resources_remaining}.

    On success the run's `deployment_status` is set to 'rolled_back' and its
    tfstate blob is deleted (so it stops appearing as live). On failure the
    status is restored to 'live' so the user can retry.
    """
    from backend.api.services.azure_blob_service import blob_service
    from backend.api.services.pipeline_persistence import update_pipeline_run

    def _fail(msg: str) -> dict:
        # Restore to 'live' (infra may still exist) and record WHY, so the
        # Deployments view can show the failure and the user can retry.
        update_pipeline_run(run_id, deployment_status="live", deployment_error=msg)
        logger.warning("[teardown] run %s — failed: %s", run_id, msg)
        return {"ok": False, "error": msg}

    # Mark in-flight and clear any prior teardown error.
    update_pipeline_run(run_id, deployment_status="destroying", deployment_error="")

    files = _collect_terraform_files(run_id)
    if not files:
        return _fail("No Terraform project found for this run.")

    creds, reason = tools.resolve_azure_credentials_ids(user_id, org_id)
    if creds is None:
        return _fail(reason)

    backend_tf = tools.build_backend_tf(run_id, org_id)
    if backend_tf is None:
        return _fail("Remote Terraform state backend not configured.")

    workdir = tempfile.mkdtemp(prefix=f"nephelix_destroy_{run_id[:8]}_")
    try:
        for name, content in files.items():
            (Path(workdir) / name).write_text(content or "", encoding="utf-8")
        (Path(workdir) / "backend.tf").write_text(backend_tf, encoding="utf-8")

        env = tools.build_apply_env(creds)
        init = tools.tf_init(workdir, env)
        if not init.ok:
            return _fail(f"terraform init failed: {init.tail}")

        logger.info("[teardown] run %s — destroying …", run_id)
        dest = tools.tf_destroy(workdir, env)
        if not dest.ok:
            return _fail(f"terraform destroy failed: {dest.tail}")

        # Clean: drop the now-empty state so it no longer lists as deployed,
        # and clear any prior error.
        blob_service.delete_state_blob(run_id, org_id)
        # Best-effort: remove the run's external secrets from the vault.
        try:
            refs = _collect_external_secret_refs(run_id)
            if refs:
                from backend.api.services.vcs_credentials import delete_external_secrets
                delete_external_secrets(user_id, org_id, refs)
        except Exception as exc:
            logger.info("[teardown] external-secret cleanup skipped: %s", exc)
        update_pipeline_run(
            run_id, deployment_status="rolled_back",
            state_backend_ref="", deployment_error="",
        )
        logger.info("[teardown] run %s — destroyed + state removed", run_id)
        return {"ok": True, "error": None}
    except Exception as exc:
        logger.error("[teardown] run %s — error: %s", run_id, exc, exc_info=True)
        return _fail(f"teardown error: {exc}")
    finally:
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)
