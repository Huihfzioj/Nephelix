"""Process-local store for operator-supplied EXTERNAL secrets, keyed by run_id.

When a data dependency is kept EXTERNAL (e.g. a MongoDB Atlas cluster) rather
than provisioned as a managed service, the app still needs that service's
connection string. The operator supplies it in the wizard; we keep it HERE — in
process memory — deliberately OUT of the checkpointed PipelineState (which is
serialized to Postgres), so the secret never lands in the DB. The observability
node reads it at deploy time and writes it straight into the app's Kubernetes
Secret, where it belongs.

Same pattern as `sandbox_registry`: a module-level dict, not durable. A secret
set here survives for the life of the server process (which is the whole run);
on a restart it's gone (re-enter at the gate). Single-process only.
"""
from __future__ import annotations

import threading

_lock = threading.Lock()
# run_id -> { env_var_name: secret_value }
_store: dict[str, dict[str, str]] = {}


def set_external_secrets(run_id: str, secrets: dict[str, str]) -> None:
    """Store/merge the external secrets ({env_var: value}) for a run. Empty
    values are ignored. Never logged."""
    clean = {str(k): str(v) for k, v in (secrets or {}).items() if k and v}
    if not clean:
        return
    with _lock:
        _store.setdefault(run_id, {}).update(clean)


def get_external_secrets(run_id: str) -> dict[str, str]:
    """Return the external secrets for a run (a copy), or {} when none."""
    with _lock:
        return dict(_store.get(run_id, {}))


def pop_external_secrets(run_id: str) -> dict[str, str]:
    """Return + remove the external secrets for a run."""
    with _lock:
        return _store.pop(run_id, {})
