"""Unit tests for observability/monitor.py — health snapshot + derived alerts.

kubectl is never invoked: `_kubectl_json` and `_run` are monkeypatched with
synthetic cluster data.
"""
from backend.orchestrator.agents.observability import monitor


def _pod(name, *, ready=True, phase="Running", restarts=0, waiting=None):
    cs = {"ready": ready, "restartCount": restarts, "state": {}}
    if waiting:
        cs["state"] = {"waiting": {"reason": waiting}}
    return {
        "metadata": {"name": name, "creationTimestamp": "2026-06-05T20:00:00Z"},
        "status": {"phase": phase, "containerStatuses": [cs] if phase != "Pending" else []},
    }


def _patch(monkeypatch, pods, nodes=None, events=None):
    nodes = nodes if nodes is not None else [
        {"metadata": {"name": "n1"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    ]

    def fake_json(args, kenv, timeout=30):
        if "pods" in args:
            return {"items": pods}
        if "nodes" in args:
            return {"items": nodes}
        if "events" in args:
            return {"items": events or []}
        return None

    monkeypatch.setattr(monitor, "_kubectl_json", fake_json)
    monkeypatch.setattr(monitor, "_run", lambda *a, **k: (False, ""))  # `kubectl top` absent


def test_healthy_cluster_no_alerts(monkeypatch):
    _patch(monkeypatch, [_pod("web")])
    snap = monitor.collect_kube_health({})
    assert snap["ok"] is True
    assert snap["alerts"] == []
    assert snap["summary"]["pods_ready"] == 1
    assert snap["summary"]["pods_total"] == 1
    assert snap["summary"]["healthy"] is True


def test_crashloop_is_critical(monkeypatch):
    _patch(monkeypatch, [_pod("api", ready=False, waiting="CrashLoopBackOff")])
    snap = monitor.collect_kube_health({})
    sev = {a["severity"] for a in snap["alerts"]}
    assert "critical" in sev
    assert any("CrashLoopBackOff" in a["message"] for a in snap["alerts"])
    assert snap["summary"]["healthy"] is False


def test_pending_and_high_restarts_warn(monkeypatch):
    _patch(monkeypatch, [
        _pod("worker", phase="Pending"),
        _pod("web", restarts=7),
    ])
    snap = monitor.collect_kube_health({})
    msgs = " ".join(a["message"] for a in snap["alerts"])
    assert "Pending" in msgs
    assert "restarted 7" in msgs


def test_node_not_ready_is_critical(monkeypatch):
    nodes = [{"metadata": {"name": "n1"},
              "status": {"conditions": [{"type": "Ready", "status": "False"}]}}]
    _patch(monkeypatch, [_pod("web")], nodes=nodes)
    snap = monitor.collect_kube_health({})
    assert any(a["severity"] == "critical" and "node" in a["message"] for a in snap["alerts"])
    assert snap["summary"]["nodes_ready"] == 0


def test_unreachable_cluster_returns_error(monkeypatch):
    monkeypatch.setattr(monitor, "_kubectl_json", lambda *a, **k: None)
    monkeypatch.setattr(monitor, "_run", lambda *a, **k: (False, ""))
    snap = monitor.collect_kube_health({})
    assert snap["ok"] is False
    assert snap["error"]


def test_warning_events_collected(monkeypatch):
    events = [{"message": "Back-off pulling image", "involvedObject": {"name": "web-abc"}}]
    _patch(monkeypatch, [_pod("web")], events=events)
    snap = monitor.collect_kube_health({})
    assert any("Back-off" in w for w in snap["warnings"])


def test_age_formatting():
    # Just exercise the bucket boundaries; exact values depend on "now".
    assert monitor._age("") == ""
    assert monitor._age("not-a-date") == ""
