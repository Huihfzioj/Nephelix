"""Live health/observability for a deployed run (Azure / AKS).

The observability stage doesn't just deploy — it observes. This module collects
a real, on-demand health snapshot of a deployed cluster via `kubectl`
(pod readiness, restarts, resource usage, node status, recent warning events)
and derives actionable **alerts** from it (crash-looping pods, not-ready
workloads, pending scheduling, node problems).

Two entry points:
  * `collect_kube_health(kenv)` — given an already-authenticated KUBECONFIG env
    (the deploy stage has one), parse current health. Cheap.
  * `cluster_health(rg, cluster, arm_env)` — authenticate from scratch
    (az login + get-credentials), then collect. Used by the live endpoint so a
    deployment can be re-checked any time, even after a server restart.

Best-effort + read-only; never raises, never logs credentials.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
import subprocess
import tempfile
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _run(cmd: list[str], env: dict[str, str], timeout: int) -> tuple[bool, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode == 0, (p.stdout or "")
    except Exception as exc:
        return False, str(exc)


def _kubectl_json(args: list[str], kenv: dict[str, str], timeout: int = 30) -> Optional[dict]:
    ok, out = _run(["kubectl", *args, "-o", "json"], kenv, timeout)
    if not ok or not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _age(ts: str) -> str:
    """Compact age string (e.g. '3m', '2h', '5d') from a k8s timestamp."""
    if not ts:
        return ""
    try:
        t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        secs = (datetime.datetime.now(datetime.UTC) - t).total_seconds()
    except Exception:
        return ""
    if secs < 90:
        return f"{int(secs)}s"
    if secs < 5400:
        return f"{int(secs // 60)}m"
    if secs < 172800:
        return f"{int(secs // 3600)}h"
    return f"{int(secs // 86400)}d"


def collect_kube_health(kenv: dict[str, str], namespace: str = "default") -> dict[str, Any]:
    """Collect a health snapshot using an already-authenticated KUBECONFIG env.

    Returns a dict: {ok, captured_at, pods[], nodes[], warnings[], alerts[],
    summary{}, error}. `ok=False` + `error` when the cluster can't be reached.
    """
    snap: dict[str, Any] = {
        "ok": False, "captured_at": _now(), "namespace": namespace,
        "pods": [], "nodes": [], "warnings": [], "alerts": [],
        "summary": {}, "error": None,
    }

    pods_doc = _kubectl_json(["get", "pods", "-n", namespace], kenv)
    if pods_doc is None:
        snap["error"] = "could not reach the cluster (kubectl get pods failed)"
        return snap
    snap["ok"] = True

    # `kubectl top` — best-effort (metrics-server may be absent / not ready).
    top: dict[str, dict[str, str]] = {}
    ok, out = _run(["kubectl", "top", "pods", "-n", namespace, "--no-headers"], kenv, 30)
    if ok:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                top[parts[0]] = {"cpu": parts[1], "memory": parts[2]}

    pods = snap["pods"]
    alerts = snap["alerts"]
    ready_count = 0
    for item in pods_doc.get("items", []):
        meta = item.get("metadata", {})
        status = item.get("status", {})
        name = meta.get("name", "")
        phase = status.get("phase", "Unknown")
        cstats = status.get("containerStatuses", []) or []
        restarts = sum(int(c.get("restartCount", 0)) for c in cstats)
        ready = bool(cstats) and all(c.get("ready") for c in cstats)
        if ready:
            ready_count += 1
        metrics = top.get(name, {})
        pods.append({
            "name": name, "phase": phase, "ready": ready, "restarts": restarts,
            "cpu": metrics.get("cpu", ""), "memory": metrics.get("memory", ""),
            "age": _age(meta.get("creationTimestamp", "")),
        })
        # ── Derived alerts ──────────────────────────────────────────────
        waiting = next((c.get("state", {}).get("waiting") for c in cstats
                        if c.get("state", {}).get("waiting")), None)
        reason = (waiting or {}).get("reason", "")
        if reason in ("CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull",
                      "CreateContainerConfigError"):
            alerts.append({"severity": "critical", "resource": name,
                           "message": f"{name}: {reason}"})
        elif phase == "Pending":
            alerts.append({"severity": "warning", "resource": name,
                           "message": f"{name} is Pending (scheduling/resources?)"})
        elif not ready and phase != "Succeeded":
            alerts.append({"severity": "warning", "resource": name,
                           "message": f"{name} is not ready ({phase})"})
        if restarts >= 5:
            alerts.append({"severity": "warning", "resource": name,
                           "message": f"{name} has restarted {restarts} times"})

    # ── Nodes ────────────────────────────────────────────────────────────
    nodes_doc = _kubectl_json(["get", "nodes"], kenv)
    for item in (nodes_doc or {}).get("items", []):
        nm = item.get("metadata", {}).get("name", "")
        conds = {c.get("type"): c.get("status")
                 for c in item.get("status", {}).get("conditions", [])}
        node_ready = conds.get("Ready") == "True"
        snap["nodes"].append({"name": nm, "ready": node_ready})
        if not node_ready:
            alerts.append({"severity": "critical", "resource": nm,
                           "message": f"node {nm} is not Ready"})

    # ── Recent warning events ────────────────────────────────────────────
    ev = _kubectl_json(["get", "events", "-n", namespace,
                        "--field-selector=type=Warning"], kenv)
    for item in (ev or {}).get("items", [])[-10:]:
        msg = (item.get("message") or "").strip()
        obj = item.get("involvedObject", {}).get("name", "")
        if msg:
            snap["warnings"].append(f"{obj}: {msg}" if obj else msg)

    snap["summary"] = {
        "pods_total": len(pods),
        "pods_ready": ready_count,
        "nodes_ready": sum(1 for n in snap["nodes"] if n["ready"]),
        "nodes_total": len(snap["nodes"]),
        "alerts": len(alerts),
        "healthy": len(alerts) == 0 and ready_count == len(pods) and len(pods) > 0,
    }
    return snap


def cluster_health(rg: str, cluster: str, arm_env: dict[str, str],
                   namespace: str = "default") -> dict[str, Any]:
    """Authenticate (az login + get-credentials) then collect a health
    snapshot. Used by the live endpoint to re-check a deployment any time."""
    if shutil.which("az") is None or shutil.which("kubectl") is None:
        return {"ok": False, "captured_at": _now(),
                "error": "az / kubectl not available on the server", "alerts": []}
    if not rg or not cluster:
        return {"ok": False, "captured_at": _now(),
                "error": "deployment has no recorded cluster to inspect", "alerts": []}
    required = ("ARM_CLIENT_ID", "ARM_CLIENT_SECRET", "ARM_TENANT_ID", "ARM_SUBSCRIPTION_ID")
    if not all(arm_env.get(k) for k in required):
        return {"ok": False, "captured_at": _now(),
                "error": "no Azure credentials to reach the cluster", "alerts": []}

    az_cfg = tempfile.mkdtemp(prefix="nephelix_mon_")
    env = {**os.environ, **arm_env, "AZURE_CONFIG_DIR": az_cfg}
    try:
        ok, out = _run(["az", "login", "--service-principal",
                        "-u", arm_env["ARM_CLIENT_ID"], "-p", arm_env["ARM_CLIENT_SECRET"],
                        "--tenant", arm_env["ARM_TENANT_ID"], "-o", "none"], env, 120)
        if not ok:
            return {"ok": False, "captured_at": _now(),
                    "error": f"az login failed: {out[-200:]}", "alerts": []}
        _run(["az", "account", "set", "-s", arm_env["ARM_SUBSCRIPTION_ID"]], env, 60)
        kubeconfig = os.path.join(az_cfg, "kubeconfig")
        ok, out = _run(["az", "aks", "get-credentials", "-g", rg, "-n", cluster,
                        "--file", kubeconfig, "--overwrite-existing", "-o", "none"], env, 120)
        if not ok:
            return {"ok": False, "captured_at": _now(),
                    "error": f"get-credentials failed: {out[-200:]}", "alerts": []}
        return collect_kube_health({**env, "KUBECONFIG": kubeconfig}, namespace)
    finally:
        try:
            _run(["az", "logout", "-o", "none"], env, 30)
        except Exception:
            pass
        shutil.rmtree(az_cfg, ignore_errors=True)
