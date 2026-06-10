"""Unit tests for the observability deploy helpers (deploy.py).

Pure helpers only — no Azure / kubectl / git is touched.
"""
import yaml

from backend.orchestrator.agents.observability import deploy


# ── _img ──────────────────────────────────────────────────────────────────────

def test_img_sanitizes_to_registry_safe():
    assert deploy._img("My Service_API") == "my-service-api"
    assert deploy._img("") == "app"
    assert deploy._img("---") == "app"


# ── _db_value_for_key ─────────────────────────────────────────────────────────

_DB = {
    "host": "db.example.com", "port": "5432", "user": "appuser",
    "dbname": "postgres", "password": "s3cret",
    "url": "postgresql://appuser:s3cret@db.example.com:5432/postgres",
}


def test_db_value_maps_postgres_keys():
    assert deploy._db_value_for_key("DATABASE_URL", _DB) == _DB["url"]
    assert deploy._db_value_for_key("DB_PASSWORD", _DB) == "s3cret"
    assert deploy._db_value_for_key("DB_HOST", _DB) == "db.example.com"
    assert deploy._db_value_for_key("DB_PORT", _DB) == "5432"
    assert deploy._db_value_for_key("POSTGRES_DB", _DB) == "postgres"
    assert deploy._db_value_for_key("PGUSER", _DB) == "appuser"


def test_db_value_ignores_non_db_and_other_datastores():
    assert deploy._db_value_for_key("JWT_SECRET", _DB) is None
    assert deploy._db_value_for_key("MONGO_URI", _DB) is None       # other datastore
    assert deploy._db_value_for_key("REDIS_HOST", _DB) is None      # other datastore
    assert deploy._db_value_for_key("MYSQL_PASSWORD", _DB) is None


# ── _wire_db ──────────────────────────────────────────────────────────────────

def test_wire_db_fills_secret_db_keys_only():
    manifest = (
        "apiVersion: v1\nkind: Secret\nmetadata:\n  name: app-secrets\n"
        "stringData:\n  DATABASE_URL: \"\"\n  DB_PASSWORD: \"\"\n  JWT_SECRET: \"\"\n  MONGO_URI: \"\"\n"
    )
    out = yaml.safe_load(deploy._wire_db(manifest, _DB))["stringData"]
    assert out["DATABASE_URL"] == _DB["url"]
    assert out["DB_PASSWORD"] == "s3cret"
    assert out["JWT_SECRET"] == ""        # untouched
    assert out["MONGO_URI"] == ""         # untouched (other datastore)


def test_wire_db_noop_without_values_or_secret():
    m = "apiVersion: v1\nkind: Secret\nstringData:\n  DB_PASSWORD: \"\"\n"
    assert deploy._wire_db(m, {}) == m                    # no db values
    assert deploy._wire_db("kind: Deployment\n", _DB) == "kind: Deployment\n"  # no secret


# ── _wire_explicit ────────────────────────────────────────────────────────────

def test_wire_explicit_exact_key_match_only():
    manifest = (
        "apiVersion: v1\nkind: Secret\nmetadata:\n  name: app-secrets\n"
        "stringData:\n  MONGO_URI: \"\"\n  JWT_SECRET: \"\"\n"
    )
    out = yaml.safe_load(
        deploy._wire_explicit(manifest, {"MONGO_URI": "mongodb+srv://real"})
    )["stringData"]
    assert out["MONGO_URI"] == "mongodb+srv://real"
    assert out["JWT_SECRET"] == ""        # not in the provided secrets → untouched


def test_wire_explicit_noop_when_empty():
    m = "kind: Secret\nstringData:\n  X: \"\"\n"
    assert deploy._wire_explicit(m, {}) == m


# ── _ensure_ingress_class ─────────────────────────────────────────────────────

def test_ensure_ingress_class_only_touches_ingress_doc():
    manifest = (
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\nspec:\n  replicas: 1\n"
        "---\n"
        "apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata:\n  name: app-ingress\nspec:\n  rules: []\n"
    )
    out = deploy._ensure_ingress_class(manifest)
    docs = {d["kind"]: d for d in yaml.safe_load_all(out)}
    # The Ingress gets the class; the Deployment spec is left alone (otherwise
    # the API server rejects "unknown field spec.ingressClassName").
    assert docs["Ingress"]["spec"]["ingressClassName"] == "nginx"
    assert "ingressClassName" not in docs["Deployment"]["spec"]


def test_ensure_ingress_class_normalizes_existing():
    manifest = (
        "kind: Ingress\nmetadata:\n  name: app-ingress\nspec:\n"
        "  ingressClassName: traefik\n  rules: []\n"
    )
    out = deploy._ensure_ingress_class(manifest)
    assert yaml.safe_load(out)["spec"]["ingressClassName"] == "nginx"


def test_ensure_ingress_class_noop_without_ingress():
    m = "kind: Deployment\nspec:\n  replicas: 1\n"
    assert deploy._ensure_ingress_class(m) == m


# ── _rewrite_images ───────────────────────────────────────────────────────────

def test_rewrite_images_qualifies_built_services():
    manifest = "    image: web:latest\n    image: other:latest\n"
    out = deploy._rewrite_images(manifest, {"web"}, "acr.azurecr.io")
    assert "image: acr.azurecr.io/web:latest" in out
    assert "image: other:latest" in out     # not in the built set → unchanged


def test_rewrite_images_strips_prior_registry_prefix():
    manifest = "  image: oldreg/web:1.2\n"
    out = deploy._rewrite_images(manifest, {"web"}, "acr.azurecr.io")
    assert "acr.azurecr.io/web:latest" in out


# ── _pick_service ─────────────────────────────────────────────────────────────

_SERVICES = [{"name": "frontend", "path": "client"}, {"name": "backend", "path": "server"}]


def test_pick_service_backend_and_frontend():
    assert deploy._pick_service(_SERVICES, {"backend": "FROM node"}, "backend")["name"] == "backend"
    assert deploy._pick_service(_SERVICES, {}, "frontend")["name"] == "frontend"


def test_pick_service_backend_falls_back_to_dockerfile_owner():
    svcs = [{"name": "frontend", "path": "f"}, {"name": "svc1", "path": "s"}]
    # No obviously-"backend"-named service → pick the non-frontend one with a Dockerfile.
    assert deploy._pick_service(svcs, {"svc1": "FROM x"}, "backend")["name"] == "svc1"


def test_pick_service_frontend_none_when_absent():
    assert deploy._pick_service([{"name": "api", "path": "api"}], {}, "frontend") is None
