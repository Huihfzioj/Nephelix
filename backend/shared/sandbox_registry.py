"""Process-local registry for live sandbox handles, keyed by run_id.

The pipeline runs on a LangGraph checkpointer, which serialises the whole
`PipelineState` after every node. A live `GitHubAdapter` (the ACI sandbox
handle) is NOT serialisable (`TypeError: Type is not msgpack serializable:
GitHubAdapter`), so it must NOT live in the graph state.

Instead `setup_sandbox` stashes the adapter here keyed by `run_id`; the
nodes that need it (`source_security_scan`, `cleanup_sandbox`) look it up,
and `cleanup_sandbox` pops it on teardown. The handle never enters the
checkpoint, so the state stays fully serialisable.

In-process only (same lifetime as the in-memory run store) — which matches
the sandbox's own lifetime: it's created and destroyed within a single
pipeline run, well before any restart would matter.
"""
from __future__ import annotations

from typing import Any

_SANDBOXES: dict[str, Any] = {}


def set_sandbox(run_id: str, adapter: Any) -> None:
    _SANDBOXES[run_id] = adapter


def get_sandbox(run_id: str) -> Any | None:
    return _SANDBOXES.get(run_id)


def pop_sandbox(run_id: str) -> Any | None:
    """Remove and return the sandbox for `run_id` (None if absent)."""
    return _SANDBOXES.pop(run_id, None)
