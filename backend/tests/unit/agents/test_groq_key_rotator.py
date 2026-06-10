"""Unit tests for GroqKeyRotator — round-robin key rotation with per-key
exhaustion cooldown and rate-limit error detection."""
from datetime import datetime, timedelta

import pytest

from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator


def test_requires_at_least_one_key():
    with pytest.raises(ValueError):
        GroqKeyRotator([])
    with pytest.raises(ValueError):
        GroqKeyRotator(None)


def test_starts_on_first_key():
    r = GroqKeyRotator(["a", "b", "c"])
    assert r.get_current_key() == "a"
    assert r.get_current_key_index() == 0


def test_rotate_to_next_available_key():
    r = GroqKeyRotator(["a", "b"])
    assert r.get_next_available_key() == "b"
    assert r.get_current_key_index() == 1
    # wraps back around
    assert r.get_next_available_key() == "a"


def test_exhausted_key_is_skipped():
    r = GroqKeyRotator(["a", "b", "c"])
    r.mark_key_exhausted(1)          # take "b" out of rotation
    nxt = r.get_next_available_key()
    assert nxt == "c"                # skips exhausted "b"


def test_all_keys_exhausted_returns_none():
    r = GroqKeyRotator(["a", "b"])
    r.mark_key_exhausted(0)
    r.mark_key_exhausted(1)
    assert r.get_next_available_key() is None


def test_cooldown_expiry_reenables_key():
    r = GroqKeyRotator(["a", "b"])
    r.mark_key_exhausted(1)
    # force the cooldown window to have elapsed
    r.key_metadata[1]["exhausted_at"] = datetime.now() - timedelta(seconds=120)
    assert r.is_key_available(1) is True
    # metadata reset as a side effect
    assert r.key_metadata[1]["exhausted"] is False
    assert r.key_metadata[1]["error_count"] == 0


def test_mark_exhausted_increments_error_count():
    r = GroqKeyRotator(["a"])
    r.mark_key_exhausted(0)
    r.key_metadata[0]["exhausted_at"] = None  # avoid auto-recovery path
    r.mark_key_exhausted(0)
    assert r.key_metadata[0]["error_count"] == 2


def test_mark_key_recovery_resets_state():
    r = GroqKeyRotator(["a"])
    r.mark_key_exhausted(0)
    r.mark_key_recovery(0)
    assert r.is_key_available(0) is True
    assert r.key_metadata[0]["error_count"] == 0


def test_mark_exhausted_defaults_to_current_index():
    r = GroqKeyRotator(["a", "b"])
    r.get_next_available_key()        # now on index 1
    r.mark_key_exhausted()            # no arg → current
    assert r.key_metadata[1]["exhausted"] is True


@pytest.mark.parametrize("msg", [
    "Rate limit exceeded",
    "HTTP 429 Too Many Requests",
    "quota exceeded for requests per minute",
])
def test_rate_limit_error_detected(msg):
    r = GroqKeyRotator(["a"])
    assert r.is_rate_limit_error(Exception(msg)) is True


def test_non_rate_limit_error_not_detected():
    r = GroqKeyRotator(["a"])
    assert r.is_rate_limit_error(Exception("connection refused")) is False


def test_status_shape():
    r = GroqKeyRotator(["a", "b"])
    s = r.get_status()
    assert s["total_keys"] == 2
    assert s["current_key_index"] == 0
    assert set(s["keys_metadata"].keys()) == {0, 1}
