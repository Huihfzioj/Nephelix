from __future__ import annotations

import logging

from backend.shared.schemas.finops import DiscoveredResource

logger = logging.getLogger(__name__)


def list_all_resources_k8s(creds: dict) -> list[DiscoveredResource]:
    """Return namespaces, deployments, and statefulsets from a Kubernetes cluster."""
    try:
        from kubernetes import client as k8s_client
        from backend.finops.ingestion.kubernetes import _build_kube_client
    except ImportError:
        logger.warning("[k8s] kubernetes package not installed; skipping resource discovery")
        return []

    try:
        api_client = _build_kube_client(creds)
        core_v1    = k8s_client.CoreV1Api(api_client)
        apps_v1    = k8s_client.AppsV1Api(api_client)
        discovered: list[DiscoveredResource] = []

        for ns in core_v1.list_namespace().items:
            name = ns.metadata.name
            discovered.append(DiscoveredResource(
                resource_id=f"namespace/{name}",
                resource_type="k8s_namespace",
                name=name,
                region="cluster",
                tags=ns.metadata.labels or {},
                monthly_cost_usd=0.0,
            ))

        for dep in apps_v1.list_deployment_for_all_namespaces().items:
            ns_name = dep.metadata.namespace
            d_name  = dep.metadata.name
            discovered.append(DiscoveredResource(
                resource_id=f"deployment/{ns_name}/{d_name}",
                resource_type="k8s_workload",
                name=f"{ns_name}/{d_name}",
                region="cluster",
                tags=dep.metadata.labels or {},
                monthly_cost_usd=0.0,
            ))

        for sts in apps_v1.list_stateful_set_for_all_namespaces().items:
            ns_name = sts.metadata.namespace
            s_name  = sts.metadata.name
            discovered.append(DiscoveredResource(
                resource_id=f"statefulset/{ns_name}/{s_name}",
                resource_type="k8s_workload",
                name=f"{ns_name}/{s_name}",
                region="cluster",
                tags=sts.metadata.labels or {},
                monthly_cost_usd=0.0,
            ))

        logger.info("[k8s] discovered %d resources", len(discovered))
        return discovered

    except Exception as exc:
        logger.warning("[k8s] list_all_resources failed: %s", exc)
        return []
