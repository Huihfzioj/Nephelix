# Observability Agent — Design (real, guarded `terraform apply`)

Status: **implemented (Azure)** · Phases 0–5 done; phase 6 (AWS/GCP) deferred · Author: design pass

This document specifies how to turn the placeholder
[`ObservabilityAgent`](../backend/orchestrator/agents/observability/agent.py)
into a real **deploy → observe → remediate** stage that applies the approved
Terraform against the user's connected cloud account, watches the rollout, and
remediates (rollback / retry) on failure.

The decision taken: **real apply (guarded)** — apply to the user's real
`CloudAccount`, with hard safety rails (remote state, bounded remediation,
destroy-on-failure, timeouts, cost guard).

**Decisions locked in (this revision):**
- **Cloud for v1: Azure-first.** We have working Azure credentials, so the
  apply/observe/remediate loop can be tested end-to-end against a real
  subscription before extending to AWS/GCP.
- **Remote state backend: reuse the platform's existing Azure Storage Account**
  (the one `azure_blob_service` already uses for `policies` + `artifacts`) via a
  new `tfstate` container, namespaced by `run_id` — **not** a per-user storage
  account. See §2.

---

## 1. Where it sits and what it already has

The agent is the last node:
`human_approval --approved--> observability --> END`
([graph.py:461-469](../backend/orchestrator/pipeline/graph.py#L461)). It runs
**only after** the developer approves at the human-approval gate, which itself
follows the FinOps cost report — so by the time this node runs, the cost is
known and accepted.

Inputs available on `PipelineState` when it runs:

| Source | Field | Use |
|--------|-------|-----|
| IaC generator | `state.iac_output.terraform_files` | the multi-file TF project to apply |
| IaC generator (workspace) | `<workspace>/*.tf` + `plan.json` | already-written runnable project ([validators.save_plan_json](../backend/orchestrator/agents/iac_generator/validators.py#L469)) |
| Cloud selector | `state.cloud_selection.recommended` | which provider (aws/azure/gcp) |
| Architecture | `architecture_report.observability_backends`, ingress routes, services | what to monitor / which URLs to health-check |
| FinOps | `state.iac_cost_estimate` | accepted projected cost (for the cost guard) |
| Config | `state.config.cloud_region`, `high_availability` | apply parameters |

Existing building blocks to reuse:

- **Terraform subprocess pattern** (init/plan, plugin cache, lock-file retry,
  LocalStack provider override) in
  [`validators.run_plan`](../backend/orchestrator/agents/iac_generator/validators.py#L360).
  `apply` is a small extension of this.
- **Workspace** helper `get_workspace(run_id)` — the TF project is already
  there on disk after `iac_generator`.
- **Credentials**: [`CloudAccount`](../backend/api/models/cloud.py) stores
  per-user/org creds *by reference* in Key Vault; retrieve the JSON blob with
  [`VaultManager.get_secret`](../backend/api/core/vault.py#L209). The FinOps
  agent already does exactly this lookup
  ([finops/agent.py:50-84](../backend/orchestrator/agents/finops/agent.py#L50)).
- **Status vocabulary** already exists and is unused:
  `DeploymentStatus.DEPLOYING / LIVE / ROLLED_BACK / FAILED`
  ([pipeline_state.py:16](../backend/shared/schemas/pipeline_state.py#L16)).

---

## 2. Remote Terraform state — reuse the platform Storage Account

**Why remote state is non-negotiable.** The pipeline workspace is process-local
and ephemeral; the live sandbox handle is deliberately kept out of checkpointed
state. If we `terraform apply` with the default **local** backend, the
`terraform.tfstate` lives only in that throwaway workspace. On any server
restart, resume, or new run we lose the mapping from config → created
resources, which means:

- we can no longer `destroy` what we created (orphaned, billing resources), and
- a re-apply tries to **re-create** already-existing resources → conflicts.

So a real apply **requires remote, per-run state**.

### The decision: reuse the existing platform Storage Account

A key realization removes the messy part of the original plan: **the storage
account that holds Terraform state is independent of the subscription being
deployed into.** Terraform's `backend` block and `provider` block use *separate*
credentials. So state can live in the platform's central Blob Storage (authed
with the platform storage key) while the apply creates resources in the *user's*
Azure subscription (authed with their `CloudAccount` creds). Two credential sets,
one apply.

We therefore **reuse the Storage Account `azure_blob_service` already runs**
(`AZURE_STORAGE_CONNECTION_STRING`, today holding the `policies` + `artifacts`
containers — [azure_blob_service.py:12-35](../backend/api/services/azure_blob_service.py#L12))
and add a **third container, `tfstate`**, via the same `_ensure_container`
auto-create pattern. State is namespaced by `run_id`, mirroring how
`download_run_artifacts(run_id)` already namespaces artifacts:

```hcl
# backend.tf — injected at apply time (NOT part of the delivered project,
# mirroring how run_plan swaps provider.tf for the LocalStack provider).
terraform {
  backend "azurerm" {
    storage_account_name = "<platform storage acct>"   # from settings
    container_name       = "tfstate"
    key                  = "nephelix/<org_id>/<run_id>.tfstate"
    # backend auth: platform storage account key / SAS (from settings/Key Vault)
  }
}
```

**Why this beats a per-`CloudAccount` storage account:**

- **No bootstrap chicken-and-egg.** The storage account already exists and is
  operated by the platform — there's nothing to provision per user before the
  first apply. (This is what the previous revision flagged as "step 0"; it's now
  gone.)
- **Reuses existing wiring** — connection string in settings, container
  auto-create, `run_id` namespacing. State at `tfstate/nephelix/<run_id>.tfstate`
  is the same convention as artifacts.
- **Lower user onboarding** — a user needs only *deploy* creds to their
  subscription, not a storage account in it.
- **Blob-lease locking is free and per-blob** — concurrent runs (distinct
  `run_id`) never collide; no separate lock table (the AWS S3 + DynamoDB dance is
  avoided entirely).
- **State survives** even when the user's deployed infra is destroyed — exactly
  what rollback needs.

### The caveat this introduces: secrets-in-state isolation

Terraform state can contain **actual** post-apply secret values (DB passwords,
connection strings, keys) for resources created in the user's cloud. Centralizing
that in the platform's multi-tenant storage means the platform now holds users'
infra secrets. It's not a brand-new exposure (the platform already stores the
generated Terraform + artifacts), but state is more sensitive, so the `tfstate`
container must be handled deliberately:

- **Dedicated container with a stricter access policy** — the codebase already
  separates `artifacts` from `policies` precisely so lifecycle/access can differ;
  `tfstate` gets its own, tighter policy.
- **Tenant isolation by prefix** — `tfstate/nephelix/<org_id>/<run_id>.tfstate`,
  with reads access-scoped so one tenant can't read another's state.
- **Encryption at rest** (Azure default) **+ blob versioning enabled** on the
  container for state recovery.
- **Retention/cleanup** tied to run lifecycle (needed regardless).

For the Azure-first goal — testing with our own creds — this is effectively
single-tenant, so the central storage is the obvious home today; the isolation
controls matter as soon as real external tenants apply.

> Enterprise footnote: some customers won't want their state-with-secrets in the
> vendor's storage. If that arises, offer **bring-your-own state storage in your
> subscription** as an opt-in later (a `state_backend_ref` on `CloudAccount`).
> Not needed now.

---

## 3. Module breakdown (fills the empty stubs)

The three empty sibling files map cleanly to the agent's concerns:

### `tools.py` — cloud/Terraform operations (no decisions)
Pure, side-effecting primitives, each returning a structured result:

```
init(workspace, env, backend_tf)        -> ToolResult
apply(workspace, env, *, timeout)       -> ApplyResult(outputs, created, error, raw)
outputs(workspace, env)                 -> dict[str, Any]      # terraform output -json
destroy(workspace, env, *, timeout)     -> ToolResult          # rollback
health_check(url|k8s, *, retries)       -> HealthResult        # poll ingress/LB or kubectl rollout
```

- `apply` runs `terraform apply -auto-approve -json` and parses the streaming
  JSON to extract created-resource counts + diagnostics.
- `outputs` reads the LB / ingress hostname, service URLs, etc. that the
  generated TF exposes (the iac_generator should be nudged to emit useful
  `output` blocks; if absent, health-check degrades to "applied, not probed").
- `health_check` polls the public endpoint (HTTP 2xx/3xx within N retries) for
  the container/VM path; for the K8s path it shells `kubectl rollout status`.
- All env (creds, region) is injected per-call; **nothing is logged** (creds
  come from Key Vault and must never hit logs — see §7).

### `actions.py` — bounded remediation actions
Higher-level, composable steps the loop can take:

```
retry_apply(ctx)        # transient error (throttling, eventual consistency)
rollback(ctx)           # terraform destroy of this run's state, then status=ROLLED_BACK
abort(ctx, reason)      # stop, status=FAILED, leave state for manual inspection
```

Each action is **idempotent w.r.t. the run** and records an event into the
`DeploymentReport.events` trail.

### `prompts.py` — LLM remediation reasoning
A single grounded prompt that, given the apply/health error + a fixed catalogue
of allowed actions, returns a **structured decision** (`{action, reason}`)
constrained to `{retry, rollback, abort}`. The LLM never invents shell commands;
it only **selects** from `actions.py`. This mirrors how the iac_security agent
keeps the model on rails. Deterministic fallback: if the LLM is unavailable or
returns garbage, default to `rollback` on apply failure, `retry` (once) on a
known-transient error class.

### `agent.py` — the orchestrator
Owns the loop, the `DeploymentReport`, the status transitions, and persistence.

---

## 4. The deploy → observe → remediate loop

```
status = DEPLOYING
fetch creds (CloudAccount + VaultManager)         # §7 — abort cleanly if none
inject backend.tf + provider for the real cloud   # §2
init()
for attempt in range(MAX_APPLY_ATTEMPTS):         # small, e.g. 2
    res = apply(timeout=APPLY_TIMEOUT)
    if res.ok:
        outs   = outputs()
        health = health_check(outs, retries=HEALTH_RETRIES)
        if health.ok:
            status = LIVE; break
        decision = llm_decide(health)              # retry | rollback | abort
    else:
        decision = llm_decide(res.error)           # retry | rollback | abort
    if decision == retry:   continue
    if decision == rollback: rollback(); status = ROLLED_BACK; break
    abort(); status = FAILED; break
emit DeploymentReport + status
```

Guardrails baked into the loop (the "guarded" part):

- **Bounded**: `MAX_APPLY_ATTEMPTS` (≈2) and `MAX_REMEDIATIONS` cap the loop —
  no infinite apply/destroy churn.
- **Timeouts** on every subprocess (`APPLY_TIMEOUT`, `DESTROY_TIMEOUT`),
  matching the existing 120–180s pattern in `run_plan`.
- **Cost guard**: re-check `iac_cost_estimate` against
  `config.monthly_budget_usd`; if the accepted estimate is now over budget (or a
  pre-apply `plan` shows materially more resources than priced), **abort before
  apply** rather than spend.
- **Destroy-on-partial-failure**: a failed apply often leaves *some* resources
  created; `rollback` must `destroy` to avoid orphaned billing resources.
- **Never raises**: like FinOps, a failure here produces a `FAILED`/`ROLLED_BACK`
  report, not an unhandled exception that crashes the run.

---

## 5. New state: `DeploymentReport`

Add a typed model to `pipeline_state.py` and an `Optional[DeploymentReport]`
field on `PipelineState`, persisted the same way other reports are.

```python
class DeploymentEvent(BaseModel):
    ts: str
    kind: str          # "apply_started" | "apply_failed" | "health_ok" |
                       # "remediation" | "rolled_back" | "live" | ...
    detail: str

class DeploymentReport(BaseModel):
    status: DeploymentStatus           # DEPLOYING/LIVE/ROLLED_BACK/FAILED
    cloud: str                         # aws|azure|gcp
    applied: bool
    resources_created: int = 0
    outputs: dict[str, Any] = Field(default_factory=dict)   # URLs, ARNs, …
    endpoints: list[str] = Field(default_factory=list)      # health-checkable URLs
    health_passed: bool = False
    remediations: list[str] = Field(default_factory=list)   # actions taken
    events: list[DeploymentEvent] = Field(default_factory=list)
    error: Optional[str] = None
    state_backend_ref: str = ""        # where tfstate lives (for later destroy)
    duration_seconds: float = 0.0
```

`state.status` is updated to the terminal `DeploymentStatus` so the dashboard /
status endpoint reflect `live` vs `rolled_back` vs `failed`.

---

## 6. API capture + endpoints (mirror the existing pattern)

- In [`_handle_node_event`](../backend/api/routers/pipeline.py) add an
  `observability` branch that captures `deployment_report` into
  `_runs[run_id]["deployment_report"]` (same shape as the `iac_audit_report`
  capture we added for Step 5/artifacts).
- Add `deployment_report: dict | None` to `RunStatusResponse` so the polling
  hook already used by the wizard carries it — no new fetch needed for the
  happy path.
- Persist the report to the DB row / blob alongside artifacts so a completed run
  still shows its deployment outcome after restart.
- Optional dedicated endpoint `GET /pipeline/deployment/{run_id}` for the
  standalone ObservabilityPage (with a blob fallback for old runs, like
  `/iac-artifacts`).

---

## 7. Credentials & secrets handling

There are **two distinct credential sets** in one apply (this is what lets state
stay central while resources deploy to the user's cloud, §2):

1. **Deploy creds (user's `CloudAccount`)** → the `azurerm` *provider* block,
   creating resources in the **user's** subscription.
2. **State backend creds (platform storage)** → the `azurerm` *backend* block,
   reading/writing the `tfstate` blob in the **platform's** Storage Account.

Handling:

- Resolve the target `CloudAccount` for the run (by `user_id`/`org_id` +
  `cloud_selection.recommended`, here Azure), `status == ACTIVE`. **If none
  exists, do not apply** — emit a `FAILED` report with a clear "no connected
  Azure account" message and a CTA to connect one. (This is the common demo path
  and must fail gracefully, not crash.)
- Pull the deploy credential JSON from Key Vault via `VaultManager.get_secret`,
  map it into the Azure provider env vars
  (`ARM_CLIENT_ID` / `ARM_CLIENT_SECRET` / `ARM_TENANT_ID` /
  `ARM_SUBSCRIPTION_ID`), inject **per-subprocess** in `env`. (AWS
  `AWS_ACCESS_KEY_ID/SECRET` and GCP `GOOGLE_CREDENTIALS` come in phase 6.)
- The backend block authenticates with the platform Storage **account key** (or a
  minted **SAS** — see §10.5), sourced from settings/Key Vault, not from the
  user's creds.
- **Never** write either credential set to the workspace, the checkpointed state,
  logs, or the `DeploymentReport`.
- Scope deploy creds to least privilege where possible; document the Azure
  role/RBAC the apply needs.

---

## 8. Frontend wiring (replaces the mock)

Both screens are currently fake and would consume the real `DeploymentReport`:

- **Step 8** ([PipelineStep8.tsx](../frontend/src/pages/pipeline/PipelineStep8.tsx)):
  replace the hardcoded "CloudWatch dashboards / alert rules" with:
  - a status banner (`LIVE` / `ROLLED_BACK` / `FAILED`),
  - the live **endpoints/outputs** (clickable URLs, resource IDs),
  - the **events timeline** (apply → health → remediation),
  - resources-created count + duration.
  Gate readiness on `stage === 'observability' || status in {completed, live, ...}`
  exactly like we did for the Step 4 artifact view.
- **ObservabilityPage** ([ObservabilityPage.tsx](../frontend/src/pages/ObservabilityPage.tsx)):
  promote from "Coming soon" to a per-run view of the same report (outputs,
  health, event log), fetched from `/pipeline/deployment/{run_id}`.

Add the `DeploymentReport` types to `client.ts` (mirroring the
`IacArtifactsResponse` addition).

---

## 9. Phased implementation plan

0. **`tfstate` container + `backend.tf` injection** (§2): add the `tfstate`
   container to the existing platform Storage Account (`_ensure_container`),
   enable blob versioning, and inject a per-run `azurerm` `backend.tf` at apply
   time. No per-user bootstrap — the storage account already exists. *Nothing
   real applies safely without remote state.*
1. **Schema**: `DeploymentReport` / `DeploymentEvent` + `PipelineState` field +
   `RunStatusResponse` field + API capture in `_handle_node_event`.
2. **`tools.py`**: `init/apply/outputs/destroy/health_check`, **Azure-only**
   first (`azurerm` provider + the `azurerm` state backend) to keep the
   cred/backend surface small and testable against our real subscription.
3. **`agent.py`**: the loop with guardrails (§4), deterministic remediation
   only (no LLM yet) — apply → observe → rollback-on-failure.
4. **Frontend**: real Step 8 + ObservabilityPage from the report.
5. **`prompts.py` / `actions.py`** ✅ *done*: the LLM remediation decision layers
   on top of the deterministic fallback. `actions.py` exposes the bounded
   `retry_apply` / `rollback` / `abort` (+ `record_success`) effects on a
   `RemediationContext`; `prompts.py` provides `classify_transient`,
   `deterministic_decision`, response parsing, and the guarded
   `decide_remediation`. The agent's `_apply_loop` iterates them within
   `MAX_APPLY_ATTEMPTS` / `MAX_REMEDIATIONS`. When no Groq key is configured the
   loop runs deterministic-only (retry transient once, else rollback).
6. **Extend** to AWS + GCP (provider env + backend variants — the state still
   lives in the same Azure `tfstate` container; only the *deploy* provider/creds
   change per cloud). *Still open — Azure-first by decision; deferred.*

Each phase is independently shippable; after phase 3 the pipeline genuinely
deploys + rolls back on Azure, with the UI following in phase 4.

---

## 10. Open decisions to confirm before coding

**Resolved this revision:**
- ~~State backend ownership~~ → **reuse the platform Storage Account, `tfstate`
  container, `run_id`-namespaced** (§2). No per-account storage.
- ~~Cloud scope for v1~~ → **Azure-first** (real creds available for testing).

**Still open:**
1. **Health-check definition of "LIVE"**: HTTP 2xx on the ingress/App Gateway
   URL, AKS `kubectl rollout status`, or both depending on the deploy target
   (`ServiceKind`)?
2. **Rollback default**: on apply failure, auto-`destroy` (clean but discards
   partial infra for debugging) vs leave-and-flag for manual inspection?
3. **Cost ceiling**: hard-abort if a pre-apply `plan` exceeds the FinOps
   estimate by > X%, or just warn and proceed (since the user already approved)?
4. **Idempotent re-runs**: should re-running observability on an already-`LIVE`
   run be a no-op (`plan` shows no changes) or a forced re-apply?
5. **Backend auth**: platform Storage **account key** vs a short-lived **SAS**
   token for the `azurerm` backend block (SAS is tighter but needs minting).

---

### TL;DR
The agent becomes a bounded apply→observe→remediate loop over the already-built
Terraform, using the user's `CloudAccount`+Key Vault creds for the **deploy** and
the platform's existing Azure Storage Account (new `tfstate` container,
`run_id`-namespaced) for **remote state** — the two use separate credentials, so
state stays central while resources land in the user's subscription. It emits a
`DeploymentReport` that drives a real Step 8 / ObservabilityPage. Path:
**Azure-first**, deterministic rollback, LLM remediation layered on later. The
old per-account state-storage bootstrap is gone; the new thing to get right is
**secrets-in-state isolation** on the shared `tfstate` container.
