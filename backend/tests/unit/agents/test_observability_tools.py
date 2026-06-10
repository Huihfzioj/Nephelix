"""Unit tests for observability/tools.py + azure_blob_service parsing helpers.

No Azure is contacted: the storage name/key lookup is monkeypatched and the
credential resolution is exercised on its env-var fallback path.
"""
from backend.api.services import azure_blob_service as bs
from backend.orchestrator.agents.observability import tools


# ── connection-string parsing (azure_blob_service) ────────────────────────────

_CONN = ("DefaultEndpointsProtocol=https;AccountName=myacct;"
         "AccountKey=abc123==;EndpointSuffix=core.windows.net")


def test_parse_connection_string():
    parts = bs.parse_storage_connection_string(_CONN)
    assert parts["AccountName"] == "myacct"
    assert parts["AccountKey"] == "abc123=="


def test_storage_account_name_and_key():
    assert bs.storage_account_name_and_key(_CONN) == ("myacct", "abc123==")


def test_storage_account_name_and_key_empty_when_unset():
    assert bs.storage_account_name_and_key("") == ("", "")


# ── backend.tf authoring ──────────────────────────────────────────────────────

def test_build_backend_tf(monkeypatch):
    monkeypatch.setattr(tools, "storage_account_name_and_key",
                        lambda conn=None: ("myacct", "KEY=="))
    tf = tools.build_backend_tf("run-123", "org-9")
    assert 'backend "azurerm"' in tf
    assert 'storage_account_name = "myacct"' in tf
    assert 'container_name       = "tfstate"' in tf
    assert 'key                  = "nephelix/org-9/run-123.tfstate"' in tf
    # The access key is NOT written into the file — it travels via ARM_ACCESS_KEY.
    assert "KEY==" not in tf


def test_build_backend_tf_none_without_storage(monkeypatch):
    monkeypatch.setattr(tools, "storage_account_name_and_key", lambda conn=None: ("", ""))
    assert tools.build_backend_tf("run-1") is None


def test_state_backend_ref(monkeypatch):
    monkeypatch.setattr(tools, "storage_account_name_and_key",
                        lambda conn=None: ("myacct", "k"))
    assert tools.state_backend_ref("r1", "o1") == \
        "azurerm://myacct/tfstate/nephelix/o1/r1.tfstate"


def test_backend_env(monkeypatch):
    monkeypatch.setattr(tools, "storage_account_name_and_key",
                        lambda conn=None: ("a", "thekey"))
    assert tools.backend_env() == {"ARM_ACCESS_KEY": "thekey"}


# ── credential resolution — env fallback ──────────────────────────────────────

def test_resolve_creds_env_fallback(monkeypatch):
    for k in ("ARM_CLIENT_ID", "ARM_CLIENT_SECRET", "ARM_TENANT_ID", "ARM_SUBSCRIPTION_ID"):
        monkeypatch.setenv(k, f"val-{k}")
    creds, reason = tools.resolve_azure_credentials_ids("", "")
    assert creds is not None
    assert reason == ""
    assert creds.source == "env"
    assert creds.subscription_id == "val-ARM_SUBSCRIPTION_ID"
    assert creds.env["ARM_CLIENT_ID"] == "val-ARM_CLIENT_ID"


def test_resolve_creds_none_when_unavailable(monkeypatch):
    for k in ("ARM_CLIENT_ID", "ARM_CLIENT_SECRET", "ARM_TENANT_ID", "ARM_SUBSCRIPTION_ID"):
        monkeypatch.delenv(k, raising=False)
    creds, reason = tools.resolve_azure_credentials_ids("", "")
    assert creds is None
    assert "No Azure credentials" in reason


def test_tf_output_raw_handles_missing(monkeypatch):
    # A missing output → terraform errors → ok=False → "".
    monkeypatch.setattr(tools, "_run_tf",
                        lambda *a, **k: tools.TfResult(ok=False, returncode=1, stderr="no output"))
    assert tools.tf_output_raw("/tmp", {}, "nope") == ""
