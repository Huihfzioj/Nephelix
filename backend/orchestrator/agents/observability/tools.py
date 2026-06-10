"""Low-level operations for the observability/deploy stage (Azure, v1).

Pure, side-effecting primitives with NO decision logic — the agent
(`agent.py`) composes these into the guarded apply → observe → remediate loop.

Two credential sets are in play (see docs/observability-agent-design.md §7):
  * DEPLOY  — the user's Azure service principal (`ARM_CLIENT_*`) → the
    `azurerm` provider creates resources in THEIR subscription.
  * BACKEND — the platform Storage Account access key (`ARM_ACCESS_KEY`) → the
    `azurerm` remote-state backend reads/writes the run's tfstate blob in OUR
    storage. Kept separate so state stays central while infra lands in the
    user's cloud.

Nothing here logs, persists, or returns credential material.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from backend.api.services.azure_blob_service import (
    STATE_CONTAINER_NAME,
    storage_account_name_and_key,
)
from backend.shared.schemas.pipeline_state import PipelineState

logger = logging.getLogger(__name__)

# Sensitive output names we refuse to surface in the report, even though the
# values would otherwise be visible via `terraform output -json`.
_SENSITIVE_HINTS = ("password", "secret", "key", "token", "conn", "credential")


@dataclass
class TfResult:
    """Outcome of a single terraform subprocess invocation."""
    ok: bool
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def tail(self) -> str:
        """Last chunk of stderr (then stdout) for error reporting — never
        contains creds (they're injected via env, never echoed)."""
        return (self.stderr or self.stdout or "").strip()[-2000:]


@dataclass
class AzureCreds:
    """Resolved Azure deploy credentials + where they came from."""
    env: dict[str, str] = field(default_factory=dict)   # ARM_* for the provider
    source: str = ""                                     # "cloud_account" | "env"
    subscription_id: str = ""


# ── Credentials ──────────────────────────────────────────────────────────────

def resolve_azure_credentials(state: PipelineState) -> tuple[Optional[AzureCreds], str]:
    """Resolve the Azure DEPLOY credentials for a run's state. Thin wrapper
    over `resolve_azure_credentials_ids` using the run's owner."""
    return resolve_azure_credentials_ids(
        getattr(state, "user_id", "") or "",
        getattr(state, "org_id", "") or "",
    )


def resolve_azure_credentials_ids(user_id: str, org_id: str) -> tuple[Optional[AzureCreds], str]:
    """Resolve the Azure DEPLOY credentials for a given owner.

    Order:
      1. The user's/org's active Azure `CloudAccount` (creds from Key Vault) —
         the designed, production path.
      2. `ARM_*` already present in the process env — a convenience fallback for
         local testing / server-level creds without a CloudAccount row.

    Returns (creds, "") on success or (None, reason). Never raises; never logs
    secret values. Used by both the deploy stage and the teardown service.
    """
    # 1. CloudAccount → Key Vault
    try:
        creds = _creds_from_cloud_account(user_id, org_id)
        if creds is not None:
            return creds, ""
    except Exception as exc:  # best-effort — fall through to env
        logger.info("[observability] cloud-account cred lookup failed: %s", exc)

    # 2. Environment fallback
    env_keys = ("ARM_CLIENT_ID", "ARM_CLIENT_SECRET", "ARM_TENANT_ID", "ARM_SUBSCRIPTION_ID")
    if all(os.environ.get(k) for k in env_keys):
        return AzureCreds(
            env={k: os.environ[k] for k in env_keys},
            source="env",
            subscription_id=os.environ["ARM_SUBSCRIPTION_ID"],
        ), ""

    return None, (
        "No Azure credentials available — connect an Azure cloud account, or set "
        "ARM_CLIENT_ID/ARM_CLIENT_SECRET/ARM_TENANT_ID/ARM_SUBSCRIPTION_ID."
    )


def _creds_from_cloud_account(user_id: str, org_id: str) -> Optional[AzureCreds]:
    """Load the owner's active Azure CloudAccount creds from Key Vault and map
    them to ARM_* env vars. Returns None when there's no such account."""
    from backend.api.core.vault import VaultManager
    from backend.api.db.session import SessionLocal
    from backend.api.models.cloud import CloudAccount, CloudAccountStatus, CloudType
    from backend.finops.service import _resolve_vault
    from backend.shared.config import settings

    user_id = user_id or ""
    org_id = org_id or ""
    if not user_id and not org_id:
        return None

    db = SessionLocal()
    try:
        q = db.query(CloudAccount).filter(
            CloudAccount.cloud_type == CloudType.AZURE,
            CloudAccount.status == CloudAccountStatus.ACTIVE,
        )
        # Prefer an org-scoped account when the run is org-scoped, else personal.
        if org_id:
            q = q.filter(CloudAccount.org_id == org_id)
        else:
            q = q.filter(CloudAccount.user_id == user_id)
        account = q.first()
        if account is None:
            return None

        vault = VaultManager(
            settings.AZURE_SUBSCRIPTION_ID,
            os.environ.get("VAULT_RESOURCE_GROUP", "nephelix-vaults-rg"),
            os.environ.get("AZURE_LOCATION", "eastus"),
        )
        raw = vault.get_secret(_resolve_vault(account, vault, db), account.credentials_ref)
        c = json.loads(raw)
        env = {
            "ARM_CLIENT_ID": c["client_id"],
            "ARM_CLIENT_SECRET": c["client_secret"],
            "ARM_TENANT_ID": c["tenant_id"],
            "ARM_SUBSCRIPTION_ID": c["subscription_id"],
        }
        return AzureCreds(env=env, source="cloud_account",
                          subscription_id=c["subscription_id"])
    finally:
        db.close()


# ── Remote-state backend wiring ──────────────────────────────────────────────

def build_backend_tf(run_id: str, org_id: str = "") -> Optional[str]:
    """Author the `azurerm` remote-state backend block for this run, pointing at
    the platform Storage Account's `tfstate` container, namespaced by run_id.

    The storage access key is NOT written here — it's supplied to terraform via
    the `ARM_ACCESS_KEY` env var (see `backend_env`). Returns None when the
    platform storage isn't configured (caller then can't safely apply).
    """
    account_name, account_key = storage_account_name_and_key()
    if not account_name or not account_key:
        return None
    prefix = f"nephelix/{org_id}/" if org_id else "nephelix/"
    key = f"{prefix}{run_id}.tfstate"
    return (
        "terraform {\n"
        '  backend "azurerm" {\n'
        f'    storage_account_name = "{account_name}"\n'
        f'    container_name       = "{STATE_CONTAINER_NAME}"\n'
        f'    key                  = "{key}"\n'
        "  }\n"
        "}\n"
    )


def state_backend_ref(run_id: str, org_id: str = "") -> str:
    """Human-readable pointer to where this run's tfstate lives (for the report
    and any later destroy)."""
    account_name, _ = storage_account_name_and_key()
    prefix = f"nephelix/{org_id}/" if org_id else "nephelix/"
    return f"azurerm://{account_name}/{STATE_CONTAINER_NAME}/{prefix}{run_id}.tfstate"


def backend_env() -> dict[str, str]:
    """Env for the azurerm BACKEND auth: the platform storage account key.
    Empty when storage isn't configured."""
    _, account_key = storage_account_name_and_key()
    return {"ARM_ACCESS_KEY": account_key} if account_key else {}


def build_apply_env(creds: AzureCreds) -> dict[str, str]:
    """Full env for terraform: inherited env + DEPLOY creds (ARM_CLIENT_*) +
    BACKEND key (ARM_ACCESS_KEY) + a shared plugin cache. Never logged."""
    env = os.environ.copy()
    env.update(creds.env)
    env.update(backend_env())
    cache = str(Path.home() / ".terraform.d" / "plugin-cache")
    os.makedirs(cache, exist_ok=True)
    env["TF_PLUGIN_CACHE_DIR"] = cache
    env.setdefault("TF_IN_AUTOMATION", "1")
    return env


# ── Terraform primitives ─────────────────────────────────────────────────────

def _terraform_bin() -> Optional[str]:
    return shutil.which("terraform")


def _run_tf(args: list[str], workdir: str, env: dict[str, str],
            timeout: int) -> TfResult:
    """Run one terraform subprocess. Returns a TfResult; never raises for a
    non-zero exit or timeout (those become ok=False)."""
    tf = _terraform_bin()
    if not tf:
        return TfResult(ok=False, returncode=127, stderr="terraform binary not found on PATH")
    try:
        proc = subprocess.run(
            [tf, *args, "-no-color"],
            cwd=workdir, capture_output=True, text=True, timeout=timeout, env=env,
        )
        return TfResult(ok=(proc.returncode == 0), returncode=proc.returncode,
                        stdout=proc.stdout or "", stderr=proc.stderr or "")
    except subprocess.TimeoutExpired:
        return TfResult(ok=False, returncode=124,
                        stderr=f"terraform {args[0]} timed out after {timeout}s")
    except Exception as exc:
        return TfResult(ok=False, returncode=1, stderr=f"terraform {args[0]} error: {exc}")


def tf_init(workdir: str, env: dict[str, str], timeout: int = 300) -> TfResult:
    # -reconfigure: the workspace may carry a prior local-backend init from the
    # generator's validation pass; we're (re)pointing it at the remote backend.
    return _run_tf(["init", "-reconfigure", "-input=false"], workdir, env, timeout)


def tf_plan(workdir: str, env: dict[str, str], timeout: int = 300) -> TfResult:
    return _run_tf(["plan", "-input=false", "-lock-timeout=120s"], workdir, env, timeout)


def tf_apply(workdir: str, env: dict[str, str], timeout: int = 1800) -> TfResult:
    return _run_tf(["apply", "-auto-approve", "-input=false", "-lock-timeout=120s"],
                   workdir, env, timeout)


def tf_destroy(workdir: str, env: dict[str, str], timeout: int = 1800) -> TfResult:
    return _run_tf(["destroy", "-auto-approve", "-input=false", "-lock-timeout=120s"],
                   workdir, env, timeout)


def tf_outputs(workdir: str, env: dict[str, str], timeout: int = 60) -> dict[str, Any]:
    """Return non-sensitive terraform outputs as {name: value}. Sensitive
    outputs (by terraform's own flag or by name heuristic) are dropped."""
    res = _run_tf(["output", "-json"], workdir, env, timeout)
    if not res.ok or not res.stdout.strip():
        return {}
    try:
        raw = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}
    out: dict[str, Any] = {}
    for name, meta in (raw.items() if isinstance(raw, dict) else []):
        if not isinstance(meta, dict):
            continue
        if meta.get("sensitive"):
            continue
        if any(h in name.lower() for h in _SENSITIVE_HINTS):
            continue
        out[name] = meta.get("value")
    return out


def tf_output_raw(workdir: str, env: dict[str, str], name: str,
                  timeout: int = 60) -> str:
    """Read a single output's RAW value (`terraform output -raw <name>`).

    Unlike `tf_outputs`, this returns sensitive / DB-credential outputs (the
    deploy stage needs them to wire the app's Secret). Empty when the output
    doesn't exist. Never logged by the caller."""
    res = _run_tf(["output", "-raw", name], workdir, env, timeout)
    return res.stdout.strip() if res.ok else ""


def tf_resource_count(workdir: str, env: dict[str, str], timeout: int = 60) -> int:
    """Count managed resources in state (`terraform state list`)."""
    res = _run_tf(["state", "list"], workdir, env, timeout)
    if not res.ok:
        return 0
    return sum(1 for line in res.stdout.splitlines() if line.strip())
