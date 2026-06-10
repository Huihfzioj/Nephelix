"""Unit tests for FinOps alert dispatch routing.

`dispatch_alerts` is the routing layer: it filters destinations by enabled
flag and subscribed event list, then dispatches email vs webhook. The actual
SMTP/HTTP senders are mocked — we assert *which* destinations get called.
"""
from types import SimpleNamespace
from unittest.mock import patch

from backend.finops import alerts


def _dest(type_, destination, *, enabled=True, events=("budget_exceeded",)):
    # Mimic the AlertDestination ORM object the function consumes: it reads
    # .enabled, .events, .type.value, .destination.
    return SimpleNamespace(
        enabled=enabled,
        events=list(events),
        type=SimpleNamespace(value=type_),
        destination=destination,
    )


def test_email_destination_dispatched():
    dests = [_dest("email", "ops@example.com")]
    with patch.object(alerts, "_send_email") as em, \
         patch.object(alerts, "_send_webhook") as wh:
        alerts.dispatch_alerts(dests, "budget_exceeded", "prod", {"spend": 100})
    em.assert_called_once()
    assert em.call_args.args[0] == "ops@example.com"
    wh.assert_not_called()


def test_webhook_destination_dispatched_with_payload():
    dests = [_dest("webhook", "https://hooks.example.com/x")]
    with patch.object(alerts, "_send_email") as em, \
         patch.object(alerts, "_send_webhook") as wh:
        alerts.dispatch_alerts(dests, "budget_exceeded", "prod", {"spend": 100})
    wh.assert_called_once()
    url, payload = wh.call_args.args
    assert url == "https://hooks.example.com/x"
    assert payload["event"] == "budget_exceeded"
    assert payload["account"] == "prod"
    assert payload["details"] == {"spend": 100}
    em.assert_not_called()


def test_disabled_destination_skipped():
    dests = [_dest("email", "ops@example.com", enabled=False)]
    with patch.object(alerts, "_send_email") as em:
        alerts.dispatch_alerts(dests, "budget_exceeded", "prod", {})
    em.assert_not_called()


def test_unsubscribed_event_skipped():
    dests = [_dest("email", "ops@example.com", events=["anomaly"])]
    with patch.object(alerts, "_send_email") as em:
        alerts.dispatch_alerts(dests, "budget_exceeded", "prod", {})
    em.assert_not_called()


def test_mixed_destinations_routed_independently():
    dests = [
        _dest("email", "a@example.com"),
        _dest("webhook", "https://h/x"),
        _dest("email", "b@example.com", enabled=False),   # skipped
        _dest("email", "c@example.com", events=["other"]),  # skipped
    ]
    with patch.object(alerts, "_send_email") as em, \
         patch.object(alerts, "_send_webhook") as wh:
        alerts.dispatch_alerts(dests, "budget_exceeded", "prod", {})
    assert em.call_count == 1
    assert wh.call_count == 1
