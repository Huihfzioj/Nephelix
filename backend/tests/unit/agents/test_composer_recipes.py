"""Unit tests for the recipe composer + recipe selection.

Covers the `raw` nested-block support, `sensitive` output rendering, and the
provider/external-service recipe matching.
"""
import yaml

from backend.orchestrator.agents.iac_generator import composer as c


# ── raw nested HCL blocks ─────────────────────────────────────────────────────

def test_render_resource_raw_block():
    r = {
        "type": "azurerm_linux_web_app", "name": "backend",
        "inputs": {"name": '"app"'},
        "raw": "site_config {\n  application_stack {\n    docker_image_name = \"x\"\n  }\n}",
    }
    out = c._render_resource(r, {})
    # Rendered as a BLOCK (no `= {`), so the azurerm provider accepts it.
    assert "site_config {" in out
    assert "application_stack {" in out
    assert "site_config = {" not in out


# ── sensitive outputs ─────────────────────────────────────────────────────────

def test_sensitive_output_marked():
    recipe = {
        "id": "t", "description": "t",
        "resources": [{"type": "null_resource", "name": "n", "inputs": {}}],
        "outputs": [
            {"name": "token", "value": "x.api_key", "sensitive": True},
            {"name": "plain", "value": "x.name"},
        ],
    }
    tf = c.render_recipe(recipe, cloud="azure", project="p", region="r")
    assert 'output "token" {' in tf
    # sensitive output must carry `sensitive = true` (else terraform plan errors).
    token_block = tf.split('output "token"')[1].split("}")[0]
    assert "sensitive = true" in token_block
    plain_block = tf.split('output "plain"')[1].split("}")[0]
    assert "sensitive" not in plain_block


# ── recipe selection ──────────────────────────────────────────────────────────

def test_select_recipe_azure_mongo_picks_appservice():
    r = c.select_recipe("azure", "monolith", ["nosql_database", "mongodb", "database"])
    assert r is not None
    assert r["id"] == "azure_appservice_staticweb"


def test_select_recipe_azure_postgres_picks_aks():
    r = c.select_recipe("azure", "microservices", ["postgres"])
    assert r is not None
    assert r["id"] == "azure_microservices_postgres"


def test_select_recipe_hint_wins():
    r = c.select_recipe("azure", "monolith", ["postgres"],
                        recipe_hint="azure_appservice_staticweb")
    assert r["id"] == "azure_appservice_staticweb"


def test_select_recipe_no_match_returns_none():
    # A cloud with no recipes.
    assert c.select_recipe("ibmcloud", "monolith", ["postgres"]) is None
