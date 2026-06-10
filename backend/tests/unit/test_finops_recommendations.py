"""Unit tests for the FinOps recommendation / anomaly / forecast engine.

All functions here are pure (operate on CostSummary value objects), so the
tests construct small synthetic summaries and assert the derived signals:
budget alerts, top-spender / spike / idle / reserved / transfer / region
recommendations, z-score anomalies, half-window comparison, and the linear
forecast.
"""
from backend.finops.recommendations import (
    detect_anomaly_days,
    detect_service_anomalies,
    generate_comparison,
    generate_recommendations,
    generate_forecast,
    _period_days,
)
from backend.shared.schemas.finops import (
    CostSummary, DailyCost, ServiceCost,
)


def _daily(values, start_day=1):
    return [DailyCost(date=f"2026-01-{start_day + i:02d}", cost_usd=v)
            for i, v in enumerate(values)]


def _summary(**kw):
    base = dict(
        period_start="2026-01-01",
        period_end="2026-01-31",
        total_cost_usd=0.0,
    )
    base.update(kw)
    if "total_cost_usd" not in kw and base.get("daily_costs"):
        base["total_cost_usd"] = sum(d.cost_usd for d in base["daily_costs"])
    return CostSummary(**base)


# ── anomaly detection ─────────────────────────────────────────────────────
def test_detect_anomaly_days_flags_spike():
    daily = _daily([10, 10, 10, 10, 100])
    out = detect_anomaly_days(daily, threshold_pct=50.0)
    assert len(out) == 1
    assert out[0].cost_usd == 100
    assert out[0].z_score > 0


def test_detect_anomaly_days_needs_two_points():
    assert detect_anomaly_days(_daily([5])) == []


def test_detect_anomaly_days_none_when_flat():
    assert detect_anomaly_days(_daily([10, 10, 10, 10])) == []


def test_detect_service_anomalies_sorted_by_deviation():
    daily_by_service = {
        "EC2":     _daily([10, 10, 10, 200]),
        "S3":      _daily([5, 5, 5, 5]),       # flat → no anomaly
    }
    out = detect_service_anomalies(daily_by_service)
    assert [a.service for a in out] == ["EC2"]
    assert out[0].expected_cost_usd > 0


def test_detect_service_anomalies_skips_short_series():
    out = detect_service_anomalies({"EC2": _daily([10, 500])})  # <3 points
    assert out == []


# ── comparison ────────────────────────────────────────────────────────────
def test_generate_comparison_trend_up():
    daily = _daily([1, 1, 1, 10, 10, 10])
    cmp = generate_comparison(_summary(daily_costs=daily))
    assert cmp is not None
    assert cmp.trend == "up"
    assert cmp.current_period_usd > cmp.previous_period_usd


def test_generate_comparison_needs_six_days():
    assert generate_comparison(_summary(daily_costs=_daily([1, 2, 3]))) is None


def test_generate_comparison_flat():
    cmp = generate_comparison(_summary(daily_costs=_daily([10, 10, 10, 10, 10, 10])))
    assert cmp.trend == "flat"


# ── recommendations ───────────────────────────────────────────────────────
def test_budget_alert_when_projection_exceeds_budget():
    # $30 over 30 days → $30/mo projected; budget $10 → alert.
    daily = _daily([1.0] * 30)
    recs = generate_recommendations(_summary(daily_costs=daily), "azure", budget_usd=10.0)
    assert any(r.type == "budget_alert" for r in recs)


def test_no_budget_alert_under_budget():
    daily = _daily([1.0] * 30)
    recs = generate_recommendations(_summary(daily_costs=daily), "azure", budget_usd=1000.0)
    assert not any(r.type == "budget_alert" for r in recs)


def test_top_spender_recommendation():
    summary = _summary(
        daily_costs=_daily([10] * 30),
        by_service=[ServiceCost(service="EC2", cost_usd=240.0, percentage=80.0)],
        total_cost_usd=300.0,
    )
    recs = generate_recommendations(summary, "aws")
    assert any(r.type == "top_spender" and r.service == "EC2" for r in recs)


def test_reserved_hint_on_high_compute():
    summary = _summary(
        daily_costs=_daily([10] * 30),
        by_service=[ServiceCost(service="Virtual Machines", cost_usd=300.0, percentage=100.0)],
        total_cost_usd=300.0,
    )
    recs = generate_recommendations(summary, "azure")
    assert any(r.type == "reserved_hint" for r in recs)


def test_region_concentration_recommendation():
    summary = _summary(
        daily_costs=_daily([10] * 30),
        by_service=[ServiceCost(service="EC2", cost_usd=300.0, percentage=100.0)],
        by_region={"eastus": 290.0, "westus": 10.0},
        total_cost_usd=300.0,
    )
    recs = generate_recommendations(summary, "azure")
    assert any(r.type == "region_concentration" for r in recs)


def test_no_recommendations_without_services():
    recs = generate_recommendations(_summary(daily_costs=_daily([1] * 30)), "aws")
    assert recs == []


# ── forecast ──────────────────────────────────────────────────────────────
def test_forecast_increasing_trend():
    fc = generate_forecast(_summary(daily_costs=_daily([1, 2, 3, 4, 5, 6, 7])))
    assert fc.trend == "increasing"
    assert fc.predicted_cost_usd > 0
    assert fc.confidence_low_usd < fc.predicted_cost_usd < fc.confidence_high_usd


def test_forecast_empty_is_zero():
    fc = generate_forecast(_summary(daily_costs=[]))
    assert fc.predicted_cost_usd == 0.0
    assert fc.trend == "stable"


def test_forecast_stable_when_flat():
    fc = generate_forecast(_summary(daily_costs=_daily([10] * 10)))
    assert fc.trend == "stable"


# ── period helper ─────────────────────────────────────────────────────────
def test_period_days_from_dates():
    assert _period_days(_summary(period_start="2026-01-01", period_end="2026-01-11")) == 10


def test_period_days_bad_dates_defaults_to_30():
    assert _period_days(_summary(period_start="bad", period_end="worse")) == 30
