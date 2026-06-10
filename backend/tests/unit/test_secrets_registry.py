"""Unit tests for the process-local external-secrets registry."""
from backend.shared import secrets_registry as reg


def test_set_get_pop_roundtrip():
    reg.pop_external_secrets("r1")  # clean slate
    reg.set_external_secrets("r1", {"MONGO_URI": "mongodb+srv://x"})
    assert reg.get_external_secrets("r1") == {"MONGO_URI": "mongodb+srv://x"}
    assert reg.pop_external_secrets("r1") == {"MONGO_URI": "mongodb+srv://x"}
    assert reg.get_external_secrets("r1") == {}     # popped


def test_set_merges_and_ignores_empty():
    reg.pop_external_secrets("r2")
    reg.set_external_secrets("r2", {"A": "1"})
    reg.set_external_secrets("r2", {"B": "2", "C": "", "": "x"})  # empties dropped
    assert reg.get_external_secrets("r2") == {"A": "1", "B": "2"}
    reg.pop_external_secrets("r2")


def test_get_returns_copy():
    reg.pop_external_secrets("r3")
    reg.set_external_secrets("r3", {"A": "1"})
    got = reg.get_external_secrets("r3")
    got["A"] = "mutated"
    assert reg.get_external_secrets("r3")["A"] == "1"   # store not affected
    reg.pop_external_secrets("r3")


def test_unknown_run_is_empty():
    assert reg.get_external_secrets("does-not-exist") == {}
    assert reg.pop_external_secrets("does-not-exist") == {}
