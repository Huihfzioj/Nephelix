"""Unit tests for the env-var secret/config/review classifier.

Precedence under test: SECRET patterns > CONFIG patterns > value heuristic >
review. Secret false-positives (PUBLIC_KEY, SECRET_NAME, AUTH_URL, …) must
fall through to config, and connection-URL names must classify as secret.
"""
from backend.orchestrator.agents.code_intelligence.secret_classifier import (
    classify_env_var,
    classify_env_vars,
)


# ── secret detection ──────────────────────────────────────────────────────
def test_password_is_secret():
    assert classify_env_var("DB_PASSWORD") == "secret"


def test_api_key_is_secret():
    assert classify_env_var("STRIPE_API_KEY") == "secret"


def test_connection_url_is_secret():
    assert classify_env_var("DATABASE_URL") == "secret"
    assert classify_env_var("MONGODB_URI") == "secret"
    assert classify_env_var("REDIS_URL") == "secret"


def test_sentry_dsn_is_secret():
    assert classify_env_var("SENTRY_DSN") == "secret"


# ── secret false-positives fall through to config ─────────────────────────
def test_public_key_is_not_secret():
    assert classify_env_var("JWT_PUBLIC_KEY") != "secret"


def test_secret_name_reference_is_not_secret():
    # A reference to a secret's NAME/ARN is config, not the value itself.
    assert classify_env_var("DB_SECRET_NAME") == "config"
    assert classify_env_var("DB_SECRET_ARN") == "config"


def test_token_expiry_is_not_secret():
    # TOKEN_EXPIRE is a documented secret false-positive — it must not be
    # treated as a secret (no config token matches, so it lands in review).
    assert classify_env_var("ACCESS_TOKEN_EXPIRE") != "secret"


def test_auth_url_is_config():
    assert classify_env_var("OAUTH_AUTH_URL") == "config"


# ── config detection ──────────────────────────────────────────────────────
def test_host_and_port_are_config():
    assert classify_env_var("DB_HOST") == "config"
    assert classify_env_var("DB_PORT") == "config"


def test_log_level_is_config():
    assert classify_env_var("LOG_LEVEL") == "config"


def test_region_is_config():
    assert classify_env_var("AWS_REGION") == "config"


def test_api_version_prefix_is_config():
    assert classify_env_var("API_V1_STR") == "config"


# ── value heuristic tiebreaker ────────────────────────────────────────────
def test_blank_required_unknown_name_is_secret():
    # No name signal, required, explicitly-blank placeholder → operator secret.
    assert classify_env_var("FOO_BAR", required=True, default_value="") == "secret"


def test_blank_optional_unknown_name_is_review():
    assert classify_env_var("FOO_BAR", required=False, default_value="") == "review"


def test_concrete_default_is_config():
    assert classify_env_var("FOO_BAR", default_value="42") == "config"


def test_no_signal_is_review():
    assert classify_env_var("FOO_BAR") == "review"


def test_empty_name_is_review():
    assert classify_env_var("") == "review"


# ── bucketing ─────────────────────────────────────────────────────────────
def test_classify_env_vars_buckets_each_name_once():
    out = classify_env_vars(
        required={"DB_PASSWORD", "DB_HOST", "MYSTERY"},
        optional={"LOG_LEVEL"},
        defaults={"MYSTERY": ""},
    )
    assert out["secret"] == ["DB_PASSWORD", "MYSTERY"]
    assert set(out["config"]) == {"DB_HOST", "LOG_LEVEL"}
    assert out["review"] == []
    # No name appears in more than one bucket.
    all_names = out["secret"] + out["config"] + out["review"]
    assert len(all_names) == len(set(all_names))


def test_required_wins_over_optional_for_duplicate():
    # Name in both required and optional with a blank default → secret (required).
    out = classify_env_vars(
        required={"SHARED"},
        optional={"SHARED"},
        defaults={"SHARED": ""},
    )
    assert out["secret"] == ["SHARED"]
    assert "SHARED" not in out["review"]
