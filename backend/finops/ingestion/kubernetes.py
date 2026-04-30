from __future__ import annotations

"""
Kubernetes cost ingestion.

Follows OptScale's proportional allocation model:
  pod_cpu_cost  = (pod_cpu_used  / node_total_cpu_used)  * node_cpu_hourly  * hours
  pod_mem_cost  = (pod_mem_used  / node_total_mem_used)  * node_mem_hourly  * hours

Metrics are collected from (in priority order):
  1. Prometheus (if prometheus_url is given in creds)
  2. Kubernetes Metrics Server API
  3. Resource requests (static fallback — least accurate)

Node hourly costs:
  - Custom cost model from creds: cpu_hourly_cost / memory_hourly_cost
  - Default (matching OptScale defaults): $0.02 / CPU-hr, $0.01 / GB-hr
"""

import base64
import logging
import math
import re
import tempfile
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger(__name__)

# Default cost model (matches OptScale defaults)
_DEFAULT_CPU_HOURLY   = 0.02   # USD / CPU-core / hour
_DEFAULT_MEM_HOURLY   = 0.01   # USD / GB / hour
_PERIOD_DAYS          = 30
_HOURS                = _PERIOD_DAYS * 24

# Efficiency threshold below which a pod is flagged for right-sizing
_CPU_RIGHTSIZING_PCT  = 20.0
_MEM_RIGHTSIZING_PCT  = 20.0
_IDLE_CPU_CORES       = 0.01   # cores — below this is considered idle

_TOP_PODS_N           = 20


# ── connection helpers ────────────────────────────────────────────────────────

def _build_kube_client(creds: dict):
    """Return a configured kubernetes ApiClient from credential dict."""
    try:
        from kubernetes import client as k8s_client, config as k8s_config
    except ImportError:
        raise RuntimeError(
            "kubernetes package not installed — run: pip install kubernetes"
        )

    if "kubeconfig" in creds:
        # base64-encoded kubeconfig YAML
        raw = base64.b64decode(creds["kubeconfig"])
        with tempfile.NamedTemporaryFile(delete=False, suffix=".yaml") as f:
            f.write(raw)
            kubeconfig_path = f.name
        try:
            k8s_config.load_kube_config(config_file=kubeconfig_path)
        finally:
            os.unlink(kubeconfig_path)
        return k8s_client.ApiClient()

    # api_server + bearer token
    configuration = k8s_client.Configuration()
    configuration.host = creds["api_server"].rstrip("/")
    configuration.verify_ssl = creds.get("verify_ssl", False)
    if "ca_cert" in creds:
        ca_data = base64.b64decode(creds["ca_cert"])
        with tempfile.NamedTemporaryFile(delete=False, suffix=".crt") as f:
            f.write(ca_data)
            configuration.ssl_ca_cert = f.name
        configuration.verify_ssl = True
    configuration.api_key = {"authorization": f"Bearer {creds['token']}"}
    configuration.api_key_prefix = {"authorization": ""}
    return k8s_client.ApiClient(configuration)


# ── node helpers ──────────────────────────────────────────────────────────────

def _cpu_str_to_cores(cpu_str: str) -> float:
    """Convert Kubernetes CPU string ('250m', '2') → float cores."""
    if cpu_str.endswith("m"):
        return int(cpu_str[:-1]) / 1000.0
    return float(cpu_str)


def _mem_str_to_gb(mem_str: str) -> float:
    """Convert Kubernetes memory string ('512Mi', '2Gi', '1G') → float GB."""
    units = {
        "Ki": 1 / (1024 ** 2),
        "Mi": 1 / 1024,
        "Gi": 1.0,
        "Ti": 1024.0,
        "K":  1 / (1000 ** 2),
        "M":  1 / 1000,
        "G":  1.0,
        "T":  1000.0,
    }
    for suffix, factor in units.items():
        if mem_str.endswith(suffix):
            return float(mem_str[: -len(suffix)]) * factor
    return float(mem_str) / (1024 ** 3)


def _extract_owner(owner_refs: list | None) -> tuple[str, str]:
    """Return (workload_kind, workload_name) from ownerReferences."""
    if not owner_refs:
        return "standalone", ""
    ref = owner_refs[0]
    kind = ref.kind or "Unknown"
    name = ref.name or ""
    # ReplicaSet → strip pod-template hash to get Deployment name
    if kind == "ReplicaSet":
        name = re.sub(r"-[a-f0-9]+-[a-z0-9]+$", "", name)
        name = re.sub(r"-[a-f0-9]{8,10}$", "", name)
        kind = "Deployment"
    return kind, name


# ── Metrics Server ────────────────────────────────────────────────────────────

def _fetch_metrics_server(api_client) -> dict[str, dict[str, float]]:
    """
    Query the Kubernetes Metrics Server for current pod CPU/memory usage.

    Returns {namespace/pod_name: {cpu_cores, mem_gb}}.
    """
    from kubernetes.client import CustomObjectsApi
    custom = CustomObjectsApi(api_client)
    usage: dict[str, dict[str, float]] = {}
    try:
        result = custom.list_cluster_custom_object(
            "metrics.k8s.io", "v1beta1", "pods"
        )
        for item in result.get("items", []):
            ns   = item["metadata"]["namespace"]
            name = item["metadata"]["name"]
            cpu_sum = 0.0
            mem_sum = 0.0
            for c in item.get("containers", []):
                u = c.get("usage", {})
                cpu_sum += _cpu_str_to_cores(u.get("cpu", "0"))
                mem_sum += _mem_str_to_gb(u.get("memory", "0"))
            usage[f"{ns}/{name}"] = {"cpu_cores": cpu_sum, "mem_gb": mem_sum}
    except Exception as exc:
        logger.warning("[k8s] Metrics Server unavailable: %s", exc)
    return usage


# ── Prometheus ────────────────────────────────────────────────────────────────

def _fetch_prometheus(
    prometheus_url: str,
    creds: dict,
    period_days: int = _PERIOD_DAYS,
) -> dict[str, dict[str, float]]:
    """
    Query Prometheus for average CPU and memory usage per pod over the period.

    Returns {namespace/pod_name: {cpu_cores, mem_gb}}.
    Following OptScale's PromQL approach (rate over period window).
    """
    try:
        import requests
    except ImportError:
        logger.warning("[k8s] requests not installed, Prometheus query skipped")
        return {}

    auth: tuple | None = None
    if "prometheus_user" in creds and "prometheus_password" in creds:
        auth = (creds["prometheus_user"], creds["prometheus_password"])

    base = prometheus_url.rstrip("/")
    window = f"{period_days}d"

    def _query(promql: str) -> list[dict]:
        try:
            r = requests.get(
                f"{base}/api/v1/query",
                params={"query": promql},
                auth=auth,
                timeout=30,
                verify=False,
            )
            r.raise_for_status()
            return r.json().get("data", {}).get("result", [])
        except Exception as exc:
            logger.warning("[k8s] Prometheus query failed (%s): %s", promql[:60], exc)
            return []

    # Average CPU usage rate per pod over the window (cores)
    cpu_results = _query(
        f'avg_over_time(rate(container_cpu_usage_seconds_total{{container!="",container!="POD"}}[5m])[{window}:5m])'
    )
    # Average memory usage per pod over the window (bytes → GB)
    mem_results = _query(
        f'avg_over_time(container_memory_usage_bytes{{container!="",container!="POD"}}[{window}])'
    )

    usage: dict[str, dict[str, float]] = {}

    for r in cpu_results:
        ns  = r["metric"].get("namespace", "")
        pod = r["metric"].get("pod", "")
        if not ns or not pod:
            continue
        key = f"{ns}/{pod}"
        usage.setdefault(key, {"cpu_cores": 0.0, "mem_gb": 0.0})
        usage[key]["cpu_cores"] += float(r["value"][1])

    for r in mem_results:
        ns  = r["metric"].get("namespace", "")
        pod = r["metric"].get("pod", "")
        if not ns or not pod:
            continue
        key = f"{ns}/{pod}"
        usage.setdefault(key, {"cpu_cores": 0.0, "mem_gb": 0.0})
        usage[key]["mem_gb"] += float(r["value"][1]) / (1024 ** 3)

    return usage


# ── Service discovery ─────────────────────────────────────────────────────────

def _build_service_map(api_client) -> dict[str, str]:
    """
    Build {namespace/pod_key → service_name} by matching pod labels to Service selectors.
    Returns a selector map: {namespace: {service_name: {label_key: label_val}}}.
    """
    from kubernetes.client import CoreV1Api
    v1 = CoreV1Api(api_client)
    selector_map: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    try:
        svcs = v1.list_service_for_all_namespaces(limit=500)
        for svc in svcs.items:
            sel = svc.spec.selector
            if not sel:
                continue
            ns   = svc.metadata.namespace
            name = svc.metadata.name
            selector_map[ns][name] = dict(sel)
    except Exception as exc:
        logger.warning("[k8s] service discovery failed: %s", exc)
    return selector_map


def _match_service(pod_labels: dict[str, str], ns: str, selector_map: dict) -> str:
    """Return the first Service whose selector is a subset of pod_labels."""
    for svc_name, selector in selector_map.get(ns, {}).items():
        if all(pod_labels.get(k) == v for k, v in selector.items()):
            return svc_name
    return ""


# ── Main ingestion function ───────────────────────────────────────────────────

def fetch_k8s_costs(creds: dict) -> tuple[Any, Any]:  # (CostSummary, K8sSummary)
    """
    Connect to a Kubernetes cluster, collect resource + cost data, and return
    a (CostSummary, K8sSummary) pair.

    Expected creds keys (one of):
      kubeconfig        — base64-encoded kubeconfig YAML
      api_server + token — direct bearer-token access

    Optional creds keys:
      prometheus_url    — Prometheus/Thanos endpoint for historical usage
      prometheus_user / prometheus_password
      cpu_hourly_cost   — override default ($0.02)
      memory_hourly_cost — override default ($0.01)
      cluster_name      — friendly name shown in reports
    """
    from backend.shared.schemas.finops import (
        CostSummary, DailyCost, ServiceCost,
        K8sSummary, NamespaceCost, NodeCost, PodCost, K8sRightSizingRec,
    )

    cpu_hourly = float(creds.get("cpu_hourly_cost",    _DEFAULT_CPU_HOURLY))
    mem_hourly = float(creds.get("memory_hourly_cost", _DEFAULT_MEM_HOURLY))
    cluster_name = creds.get("cluster_name", "k8s-cluster")

    api_client = _build_kube_client(creds)

    from kubernetes.client import CoreV1Api
    v1 = CoreV1Api(api_client)

    # ── 1. Collect node data ──────────────────────────────────────────────
    nodes_raw = v1.list_node(limit=500)
    node_info: dict[str, dict] = {}   # node_name → {cpu_cores, mem_gb, region, zone, instance_type}
    for n in nodes_raw.items:
        name     = n.metadata.name
        labels   = n.metadata.labels or {}
        capacity = n.status.capacity or {}
        cpu  = _cpu_str_to_cores(capacity.get("cpu", "0"))
        mem  = _mem_str_to_gb(capacity.get("memory", "0"))
        node_info[name] = {
            "cpu_cores":     cpu,
            "mem_gb":        mem,
            "region":        labels.get("topology.kubernetes.io/region",
                                        labels.get("failure-domain.beta.kubernetes.io/region", "")),
            "zone":          labels.get("topology.kubernetes.io/zone",
                                        labels.get("failure-domain.beta.kubernetes.io/zone", "")),
            "instance_type": labels.get("node.kubernetes.io/instance-type",
                                        labels.get("beta.kubernetes.io/instance-type", "")),
            "cpu_hourly":    cpu_hourly,
            "mem_hourly":    mem_hourly,
        }

    # ── 2. Collect pod data ───────────────────────────────────────────────
    pods_raw = v1.list_pod_for_all_namespaces(limit=2000)
    running_pods = [
        p for p in pods_raw.items
        if p.status.phase in ("Running", "Succeeded")
        and p.spec.node_name
    ]

    # ── 3. Collect service selector map ──────────────────────────────────
    selector_map = _build_service_map(api_client)

    # ── 4. Collect actual usage metrics (priority: Prometheus > Metrics Server > requests) ──
    metrics_source = "requests_only"
    pod_usage: dict[str, dict[str, float]] = {}

    prometheus_url = creds.get("prometheus_url", "")
    if prometheus_url:
        pod_usage = _fetch_prometheus(prometheus_url, creds)
        if pod_usage:
            metrics_source = "prometheus"
            logger.info("[k8s] using Prometheus metrics (%d pods)", len(pod_usage))

    if not pod_usage:
        pod_usage = _fetch_metrics_server(api_client)
        if pod_usage:
            metrics_source = "metrics_server"
            logger.info("[k8s] using Metrics Server (%d pods)", len(pod_usage))

    # ── 5. Per-pod cost allocation (OptScale proportional formula) ────────
    # First pass: aggregate usage per node so we can compute per-pod fractions.
    node_pod_usage: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: {"cpu": [], "mem": []}
    )
    pod_meta: list[dict] = []

    for pod in running_pods:
        ns       = pod.metadata.namespace
        pname    = pod.metadata.name
        node_nm  = pod.spec.node_name
        labels   = pod.metadata.labels or {}
        owners   = pod.metadata.owner_references
        wkind, wname = _extract_owner(owners)
        svc      = _match_service(labels, ns, selector_map)

        # Sum requested resources across containers
        req_cpu = 0.0
        req_mem = 0.0
        for c in (pod.spec.containers or []):
            if c.resources and c.resources.requests:
                req_cpu += _cpu_str_to_cores(c.resources.requests.get("cpu",    "0"))
                req_mem += _mem_str_to_gb(c.resources.requests.get("memory", "0"))

        key = f"{ns}/{pname}"
        actual = pod_usage.get(key, {})
        used_cpu = actual.get("cpu_cores", req_cpu)   # fall back to requests if no metrics
        used_mem = actual.get("mem_gb",    req_mem)

        node_pod_usage[node_nm]["cpu"].append(used_cpu)
        node_pod_usage[node_nm]["mem"].append(used_mem)

        pod_meta.append({
            "key":       key,
            "pod":       pname,
            "namespace": ns,
            "node":      node_nm,
            "wkind":     wkind,
            "wname":     wname,
            "service":   svc,
            "req_cpu":   req_cpu,
            "req_mem":   req_mem,
            "used_cpu":  used_cpu,
            "used_mem":  used_mem,
        })

    # Second pass: allocate node costs proportionally
    pod_costs: list[PodCost] = []
    ns_cpu:  dict[str, float] = defaultdict(float)
    ns_mem:  dict[str, float] = defaultdict(float)
    ns_pods: dict[str, int]   = defaultdict(int)

    for pm in pod_meta:
        node_nm   = pm["node"]
        ninfo     = node_info.get(node_nm, {})
        total_cpu = sum(node_pod_usage[node_nm]["cpu"]) or pm["used_cpu"] or 1e-9
        total_mem = sum(node_pod_usage[node_nm]["mem"]) or pm["used_mem"] or 1e-9

        # OptScale formula: fraction * node_hourly_cost * hours
        cpu_frac  = pm["used_cpu"] / total_cpu
        mem_frac  = pm["used_mem"] / total_mem
        cpu_cost  = cpu_frac * ninfo.get("cpu_hourly", cpu_hourly) * _HOURS
        mem_cost  = mem_frac * ninfo.get("mem_hourly", mem_hourly) * _HOURS
        total     = round(cpu_cost + mem_cost, 6)

        cpu_eff = (pm["used_cpu"] / pm["req_cpu"] * 100) if pm["req_cpu"] > 1e-9 else -1.0
        mem_eff = (pm["used_mem"] / pm["req_mem"] * 100) if pm["req_mem"] > 1e-9 else -1.0

        pod_costs.append(PodCost(
            pod=pm["pod"],
            namespace=pm["namespace"],
            node=node_nm,
            workload_kind=pm["wkind"],
            workload_name=pm["wname"],
            service=pm["service"],
            cpu_cost_usd=round(cpu_cost, 6),
            mem_cost_usd=round(mem_cost, 6),
            total_cost_usd=total,
            cpu_requested_cores=round(pm["req_cpu"], 4),
            cpu_used_cores=round(pm["used_cpu"], 4),
            mem_requested_gb=round(pm["req_mem"], 4),
            mem_used_gb=round(pm["used_mem"], 4),
            cpu_efficiency_pct=round(cpu_eff, 1),
            mem_efficiency_pct=round(mem_eff, 1),
        ))

        ns = pm["namespace"]
        ns_cpu[ns]  += cpu_cost
        ns_mem[ns]  += mem_cost
        ns_pods[ns] += 1

    # ── 6. Node cost totals ───────────────────────────────────────────────
    node_costs: list[NodeCost] = []
    for node_nm, ninfo in node_info.items():
        # Total cost = full-capacity cost for the period
        total = round(
            ninfo["cpu_cores"] * ninfo.get("cpu_hourly", cpu_hourly) * _HOURS +
            ninfo["mem_gb"]    * ninfo.get("mem_hourly", mem_hourly) * _HOURS,
            2,
        )
        node_costs.append(NodeCost(
            node=node_nm,
            instance_type=ninfo.get("instance_type", ""),
            region=ninfo.get("region", ""),
            zone=ninfo.get("zone", ""),
            cpu_cores=int(ninfo["cpu_cores"]),
            mem_gb=round(ninfo["mem_gb"], 2),
            total_cost_usd=total,
            cpu_hourly_cost=ninfo.get("cpu_hourly", cpu_hourly),
            mem_hourly_cost=ninfo.get("mem_hourly", mem_hourly),
        ))

    # ── 7. Namespace roll-ups ─────────────────────────────────────────────
    namespace_costs = [
        NamespaceCost(
            namespace=ns,
            total_cost_usd=round(ns_cpu[ns] + ns_mem[ns], 4),
            cpu_cost_usd=round(ns_cpu[ns], 4),
            mem_cost_usd=round(ns_mem[ns], 4),
            pod_count=ns_pods[ns],
        )
        for ns in sorted(ns_cpu, key=lambda n: -(ns_cpu[n] + ns_mem[n]))
    ]

    # ── 8. Right-sizing recommendations ──────────────────────────────────
    right_sizing: list[K8sRightSizingRec] = []
    for pc in pod_costs:
        issue     = ""
        cpu_rec   = pc.cpu_requested_cores
        mem_rec   = pc.mem_requested_gb

        if metrics_source != "requests_only":
            if pc.cpu_efficiency_pct >= 0 and pc.cpu_efficiency_pct < _CPU_RIGHTSIZING_PCT:
                issue = "over_provisioned_cpu" if pc.cpu_used_cores > _IDLE_CPU_CORES else "idle"
                cpu_rec = max(round(pc.cpu_used_cores * 1.25, 3), 0.01)
            if pc.mem_efficiency_pct >= 0 and pc.mem_efficiency_pct < _MEM_RIGHTSIZING_PCT:
                issue = issue or "over_provisioned_mem"
                mem_rec = max(round(pc.mem_used_gb * 1.25, 4), 0.01)

        if not issue:
            continue

        # Savings = cost difference between current request-sized vs recommended
        savings_cpu = (pc.cpu_requested_cores - cpu_rec) * cpu_hourly * _HOURS
        savings_mem = (pc.mem_requested_gb - mem_rec)    * mem_hourly * _HOURS
        savings     = round(max(savings_cpu + savings_mem, 0), 4)

        def _fmt_cpu(c: float) -> str:
            return f"{int(c * 1000)}m" if c < 1 else f"{c:.2f}"

        def _fmt_mem(g: float) -> str:
            return f"{int(g * 1024)}Mi" if g < 1 else f"{g:.2f}Gi"

        right_sizing.append(K8sRightSizingRec(
            pod=pc.pod,
            namespace=pc.namespace,
            workload=f"{pc.workload_kind}/{pc.workload_name}" if pc.workload_name else pc.pod,
            issue=issue,
            cpu_requested=_fmt_cpu(pc.cpu_requested_cores),
            cpu_recommended=_fmt_cpu(cpu_rec),
            mem_requested=_fmt_mem(pc.mem_requested_gb),
            mem_recommended=_fmt_mem(mem_rec),
            estimated_savings_usd=savings,
        ))

    right_sizing.sort(key=lambda r: -r.estimated_savings_usd)

    # ── 9. Totals ─────────────────────────────────────────────────────────
    total_cpu_cost = sum(pc.cpu_cost_usd for pc in pod_costs)
    total_mem_cost = sum(pc.mem_cost_usd for pc in pod_costs)
    grand_total    = round(total_cpu_cost + total_mem_cost, 2)

    # ── 10. Build CostSummary (namespaces as services, nodes as regions) ──
    today  = date.today()
    start  = today - timedelta(days=_PERIOD_DAYS)

    # Evenly spread the total cost across the period (K8s doesn't give us daily billing)
    daily_cost_usd = grand_total / _PERIOD_DAYS
    daily_costs = [
        DailyCost(
            date=str(start + timedelta(days=i)),
            cost_usd=round(daily_cost_usd, 2),
        )
        for i in range(_PERIOD_DAYS)
    ]

    by_service = [
        ServiceCost(
            service=nc.namespace,
            cost_usd=round(nc.total_cost_usd, 2),
            percentage=round(nc.total_cost_usd / grand_total * 100, 1) if grand_total else 0.0,
        )
        for nc in namespace_costs
    ]

    by_region: dict[str, float] = defaultdict(float)
    for nc_obj in node_costs:
        region_key = nc_obj.region or "unknown"
        by_region[region_key] += nc_obj.total_cost_usd

    summary = CostSummary(
        period_start=str(start),
        period_end=str(today),
        total_cost_usd=grand_total,
        by_service=by_service,
        by_region=dict(by_region),
        daily_costs=daily_costs,
    )

    # ── 11. K8sSummary ────────────────────────────────────────────────────
    top_pods = sorted(pod_costs, key=lambda p: -p.total_cost_usd)[:_TOP_PODS_N]

    k8s_summary = K8sSummary(
        cluster_name=cluster_name,
        period_days=_PERIOD_DAYS,
        total_cost_usd=grand_total,
        cpu_cost_usd=round(total_cpu_cost, 2),
        mem_cost_usd=round(total_mem_cost, 2),
        node_count=len(node_info),
        pod_count=len(pod_costs),
        namespace_count=len(namespace_costs),
        metrics_source=metrics_source,
        by_namespace=namespace_costs,
        by_node=node_costs,
        top_pods=top_pods,
        right_sizing=right_sizing,
    )

    logger.info(
        "[k8s] ingestion complete: nodes=%d pods=%d namespaces=%d "
        "total=$%.2f metrics=%s rightsizing=%d",
        len(node_info), len(pod_costs), len(namespace_costs),
        grand_total, metrics_source, len(right_sizing),
    )

    return summary, k8s_summary
