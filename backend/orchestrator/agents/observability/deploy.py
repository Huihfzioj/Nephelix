"""App reachability — phases B–D of the deploy (Azure / AKS, best-effort).

After phase A (`terraform apply`) stands up the cluster + ACR, this module makes
the *application* reachable:

  B. build each generated Dockerfile and push it to the run's ACR
     (`az acr build` — a cloud build, so no local Docker daemon is needed).
  C. attach the ACR to AKS, fetch kubeconfig, install an ingress controller,
     rewrite the manifests to the pushed images, and `kubectl apply` them.
  D. wait for the ingress's public IP and HTTP-probe it → app_url / reachable.

Everything is BEST-EFFORT and richly reported: each step records an event and,
on failure, a reason. A failure here never tears down the (valid) infra — it
just means the app isn't reachable yet. Requires `az`, `kubectl`, and `git` on
PATH; degrades to a clear "skipped" when prerequisites are missing.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

logger = logging.getLogger(__name__)

INGRESS_NGINX_MANIFEST = (
    "https://raw.githubusercontent.com/kubernetes/ingress-nginx/"
    "controller-v1.11.2/deploy/static/provider/cloud/deploy.yaml"
)

EventFn = Callable[[str, str], None]


def _run(cmd: list[str], env: dict[str, str], timeout: int,
         cwd: Optional[str] = None) -> tuple[bool, str]:
    """Run a command; return (ok, tail). Never raises; secrets are passed via
    env/argv that we never log here."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, env=env)
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode == 0, out.strip()[-1500:]
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    except Exception as exc:
        return False, str(exc)


def _az_base(env: dict[str, str]) -> Optional[list[str]]:
    az = shutil.which("az")
    return [az] if az else None


def deploy_app(
    *,
    run_id: str,
    repo_url: str,
    github_token: str,
    outputs: dict[str, Any],
    services: list[dict[str, str]],
    dockerfiles: dict[str, str],
    k8s_manifests: dict[str, str],
    arm_env: dict[str, str],
    event: EventFn,
    db_env: Optional[dict[str, str]] = None,
    external_secrets: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Run phases B–D. Returns a dict merged into the DeploymentReport:
    {app_deployed, app_reachable, app_url, images_pushed, app_deploy_error}."""
    res: dict[str, Any] = {
        "app_deployed": False, "app_reachable": False, "app_url": "",
        "images_pushed": [], "app_deploy_error": None, "health_snapshot": {},
    }

    def fail(msg: str) -> dict[str, Any]:
        res["app_deploy_error"] = msg
        event("app_deploy_failed", msg)
        logger.warning("[deploy] run %s — %s", run_id, msg)
        return res

    cluster = str(outputs.get("cluster_name") or "")
    rg = str(outputs.get("resource_group_name") or "")
    acr_name = str(outputs.get("acr_name") or "")
    acr_server = str(outputs.get("acr_login_server") or "")
    app_service = str(outputs.get("app_service_name") or "")

    # Route on what the Terraform actually provisioned: AKS (containers +
    # kubectl) vs PaaS App Service / Static Web Apps.
    if not cluster and not app_service:
        return fail("No AKS cluster or App Service in the outputs — infra-only "
                    "(nothing to deploy the app into).")
    if _az_base(arm_env) is None:
        return fail("`az` is required on PATH for app deployment.")

    az = _az_base(arm_env)
    # Dedicated az config dir so we don't disturb the user's CLI session.
    az_cfg = tempfile.mkdtemp(prefix="nephelix_az_")
    env = {**os.environ, **arm_env, "AZURE_CONFIG_DIR": az_cfg}

    try:
        # ── az login (service principal from ARM_* creds) ────────────────────
        event("app_deploy_started", "authenticating to Azure")
        ok, out = _run(az + [
            "login", "--service-principal",
            "-u", arm_env["ARM_CLIENT_ID"], "-p", arm_env["ARM_CLIENT_SECRET"],
            "--tenant", arm_env["ARM_TENANT_ID"], "-o", "none",
        ], env, 120)
        if not ok:
            return fail(f"az login failed: {out}")
        _run(az + ["account", "set", "-s", arm_env["ARM_SUBSCRIPTION_ID"]], env, 60)

        # ── PaaS path (App Service + Static Web Apps) ────────────────────────
        if app_service and not cluster:
            return _deploy_paas(
                az=az, env=env, res=res, event=event, fail=fail, outputs=outputs,
                rg=rg, acr_name=acr_name, acr_server=acr_server,
                repo_url=repo_url, github_token=github_token, services=services,
                dockerfiles=dockerfiles, db_env=db_env or {},
                external_secrets=external_secrets or {},
            )

        # ── AKS path requires kubectl + manifests ────────────────────────────
        if not k8s_manifests:
            return fail("No Kubernetes manifests generated — nothing to deploy.")
        if shutil.which("kubectl") is None:
            return fail("`kubectl` is required on PATH for the AKS deployment.")

        # ── Phase B: build + push images ─────────────────────────────────────
        built: set[str] = set()
        if acr_name and acr_server and dockerfiles:
            event("build_started", f"building {len(dockerfiles)} image(s) → {acr_server}")
            # Attach ACR to AKS so the kubelet can pull (idempotent, ~1–2 min).
            _run(az + ["aks", "update", "-g", rg, "-n", cluster,
                       "--attach-acr", acr_name, "-o", "none"], env, 600)
            path_by_svc = {s.get("name", ""): (s.get("path") or "").strip("/")
                           for s in (services or [])}
            clone = _clone_repo(repo_url, github_token)
            if clone is None:
                event("build_skipped", "could not clone source — skipping image build")
            else:
                try:
                    for svc, content in dockerfiles.items():
                        ctx = Path(clone)
                        sub = path_by_svc.get(svc, "")
                        if sub and (Path(clone) / sub).is_dir():
                            ctx = Path(clone) / sub
                        df = ctx / "Dockerfile.nephelix"
                        df.write_text(content, encoding="utf-8")
                        tag = f"{_img(svc)}:latest"
                        ok, out = _run(az + [
                            "acr", "build", "-r", acr_name, "-t", tag,
                            "-f", str(df), str(ctx), "-o", "none",
                        ], env, 1200)
                        if ok:
                            built.add(_img(svc))
                            res["images_pushed"].append(f"{acr_server}/{tag}")
                            event("image_pushed", f"{acr_server}/{tag}")
                        else:
                            event("image_build_failed", f"{svc}: {out[-300:]}")
                finally:
                    shutil.rmtree(clone, ignore_errors=True)
        else:
            event("build_skipped",
                  "no ACR/Dockerfiles — deploying manifests as-is (assumes public images)")

        # ── Phase C: deploy workloads ────────────────────────────────────────
        kubeconfig = os.path.join(az_cfg, "kubeconfig")
        ok, out = _run(az + ["aks", "get-credentials", "-g", rg, "-n", cluster,
                             "--file", kubeconfig, "--overwrite-existing", "-o", "none"],
                       env, 120)
        if not ok:
            return fail(f"az aks get-credentials failed: {out}")
        kenv = {**env, "KUBECONFIG": kubeconfig}

        event("ingress_install", "installing ingress-nginx controller")
        _run(["kubectl", "apply", "-f", INGRESS_NGINX_MANIFEST], kenv, 180)
        # `rollout status` blocks until the controller pod is fully ready —
        # which also brings up its admission webhook endpoint. Without this the
        # Ingress create is rejected ("no endpoints available for ...admission").
        ctrl_ready, _ = _run(["kubectl", "rollout", "status",
                              "deploy/ingress-nginx-controller", "-n", "ingress-nginx",
                              "--timeout=300s"], kenv, 330)
        if not ctrl_ready:
            event("ingress_pending",
                  "ingress-nginx controller didn't become ready (node may be too small)")

        mdir = tempfile.mkdtemp(prefix="nephelix_k8s_")
        try:
            wired = 0
            for i, (fname, content) in enumerate(k8s_manifests.items()):
                body = _rewrite_images(content, built, acr_server) if built else content
                patched = _wire_db(body, db_env or {})
                patched = _wire_explicit(patched, external_secrets or {})
                if patched != body:
                    wired += 1
                body = _ensure_ingress_class(patched)
                safe = re.sub(r"[^\w.\-]", "_", fname) or f"m{i}.yaml"
                Path(mdir, safe).write_text(body, encoding="utf-8")
            if wired:
                event("db_wired", f"injected live DB connection into {wired} manifest(s)")
            event("workloads_apply", f"kubectl apply ({len(k8s_manifests)} manifest(s))")
            ok, out = _run(["kubectl", "apply", "-f", mdir], kenv, 240)
            # The admission webhook can briefly lag behind pod-ready — retry once.
            if not ok and "ingress-nginx-controller-admission" in out:
                event("apply_retry", "admission webhook not ready yet — retrying")
                time.sleep(20)
                ok, out = _run(["kubectl", "apply", "-f", mdir], kenv, 240)
            if not ok:
                return fail(f"kubectl apply failed: {out}")
            res["app_deployed"] = True
            event("workloads_applied", "manifests applied to the cluster")
        finally:
            shutil.rmtree(mdir, ignore_errors=True)

        # Initial health snapshot (pods/nodes/alerts) using the live kubeconfig.
        try:
            from backend.orchestrator.agents.observability import monitor
            res["health_snapshot"] = monitor.collect_kube_health(kenv)
            a = res["health_snapshot"].get("alerts") or []
            event("health_captured",
                  f"{res['health_snapshot'].get('summary', {}).get('pods_ready', 0)}/"
                  f"{res['health_snapshot'].get('summary', {}).get('pods_total', 0)} pods ready"
                  + (f", {len(a)} alert(s)" if a else ""))
        except Exception as exc:
            logger.info("[deploy] health snapshot failed: %s", exc)

        # ── Phase D: expose + probe ──────────────────────────────────────────
        ip = _wait_ingress_ip(kenv, timeout=300)
        if not ip:
            res["app_deploy_error"] = (
                "workloads applied, but the ingress did not receive a public IP "
                "in time (it may still be provisioning)."
            )
            event("expose_pending", res["app_deploy_error"])
            return res
        url = f"http://{ip}/"
        res["app_url"] = url
        event("exposed", f"public IP {ip}")

        if _http_ok(url):
            res["app_reachable"] = True
            event("app_reachable", url)
        else:
            res["app_deploy_error"] = (
                f"exposed at {url} but it did not answer an HTTP probe yet "
                "(the app may still be starting)."
            )
            event("probe_pending", res["app_deploy_error"])
        return res
    except Exception as exc:
        return fail(f"app-deploy error: {exc}")
    finally:
        try:
            _run(az + ["logout", "-o", "none"], env, 30)
        except Exception:
            pass
        shutil.rmtree(az_cfg, ignore_errors=True)


# ── PaaS path (App Service + Static Web Apps) ─────────────────────────────────

_FE_PAT = re.compile(r"front|client|web|ui|spa", re.I)
_BE_PAT = re.compile(r"back|api|server|service", re.I)


def _pick_service(services: list[dict], dockerfiles: dict, role: str) -> Optional[dict]:
    """Heuristically pick the frontend / backend service by name (+ Dockerfile
    presence for the backend)."""
    svcs = services or []
    if role == "frontend":
        return next((s for s in svcs if _FE_PAT.search(s.get("name", ""))), None)
    non_fe = [s for s in svcs if not _FE_PAT.search(s.get("name", ""))]
    return (next((s for s in non_fe if _BE_PAT.search(s.get("name", ""))), None)
            or next((s for s in non_fe if s.get("name") in (dockerfiles or {})), None)
            or (non_fe[0] if non_fe else (svcs[0] if svcs else None)))


def _deploy_paas(*, az, env, res, event, fail, outputs, rg, acr_name, acr_server,
                 repo_url, github_token, services, dockerfiles, db_env,
                 external_secrets) -> dict[str, Any]:
    """Deploy onto Azure PaaS: backend as a container on App Service, frontend
    to Static Web Apps. Best-effort + richly evented; the frontend is optional
    (Static Web Apps is region-restricted and needs npm)."""
    app_service = str(outputs.get("app_service_name") or "")
    app_host = str(outputs.get("app_service_hostname") or "")
    swa_name = str(outputs.get("static_web_app_name") or "")
    swa_host = str(outputs.get("static_web_app_hostname") or "")
    swa_token = str(outputs.get("static_web_app_api_key") or "")

    clone = _clone_repo(repo_url, github_token)
    if clone is None:
        return fail("could not clone source for the PaaS deploy")
    try:
        # ── Backend → App Service (container from ACR) ───────────────────────
        backend = _pick_service(services, dockerfiles, "backend")
        if app_service and acr_name and backend and dockerfiles.get(backend["name"]):
            ctx = Path(clone) / (backend.get("path") or "").strip("/")
            if not ctx.is_dir():
                ctx = Path(clone)
            df = ctx / "Dockerfile.nephelix"
            df.write_text(dockerfiles[backend["name"]], encoding="utf-8")
            event("build_started", f"building backend image → {acr_server}")
            ok, out = _run(az + ["acr", "build", "-r", acr_name, "-t", "backend:latest",
                                 "-f", str(df), str(ctx), "-o", "none"], env, 1200)
            if not ok:
                return fail(f"backend image build failed: {out[-300:]}")
            res["images_pushed"].append(f"{acr_server}/backend:latest")
            event("image_pushed", f"{acr_server}/backend:latest")

            # App settings: external dependency creds (e.g. MONGO_URI) + any
            # managed-DB URL. `az` splits each setting on the FIRST '=', so
            # connection strings with '=' in query params are safe.
            kv = [f"{k}={v}" for k, v in {**(external_secrets or {}),
                  **({"DATABASE_URL": db_env.get("url")} if db_env.get("url") else {})}.items()
                  if k and v]
            if kv:
                _run(az + ["webapp", "config", "appsettings", "set", "-g", rg,
                           "-n", app_service, "--settings", *kv, "-o", "none"], env, 120)
                event("appsettings_set", f"{len(kv)} app setting(s)")
            # Restart so it pulls the freshly-built image (placeholder at apply).
            _run(az + ["webapp", "restart", "-g", rg, "-n", app_service, "-o", "none"], env, 120)
            res["app_deployed"] = True
            event("backend_deployed", app_host)
        elif app_service:
            event("backend_skipped", "no backend service/Dockerfile to deploy to App Service")

        # ── Frontend → Static Web Apps (best-effort) ─────────────────────────
        frontend = _pick_service(services, dockerfiles, "frontend")
        if swa_name and swa_token and frontend and shutil.which("npm"):
            fe = Path(clone) / (frontend.get("path") or "").strip("/")
            if fe.is_dir():
                event("frontend_build", "npm install && npm run build")
                if not _run(["npm", "ci"], env, 600, cwd=str(fe))[0]:
                    _run(["npm", "install"], env, 600, cwd=str(fe))
                _run(["npm", "run", "build"], env, 600, cwd=str(fe))
                out_dir = next((str(fe / d) for d in ("build", "dist", "out")
                                if (fe / d).is_dir()), str(fe))
                event("frontend_deploy", "swa deploy")
                ok, out = _run(["npx", "-y", "@azure/static-web-apps-cli", "deploy",
                                out_dir, "--deployment-token", swa_token,
                                "--env", "production"], env, 600, cwd=str(fe))
                event("frontend_deployed" if ok else "frontend_failed",
                      swa_host if ok else out[-300:])
        elif swa_name:
            event("frontend_skipped",
                  "Static Web App present, but npm/frontend unavailable — frontend not deployed")

        # ── URL + probe (prefer the frontend, else the API) ──────────────────
        url = (f"https://{swa_host}/" if swa_host else
               (f"https://{app_host}/" if app_host else ""))
        if url:
            res["app_url"] = url
            event("exposed", url)
            if _http_ok(url):
                res["app_reachable"] = True
                event("app_reachable", url)
            else:
                res["app_deploy_error"] = (
                    f"deployed at {url} but it didn't answer an HTTP probe yet "
                    "(the app may still be starting)."
                )
                event("probe_pending", res["app_deploy_error"])
        return res
    except Exception as exc:
        return fail(f"PaaS deploy error: {exc}")
    finally:
        shutil.rmtree(clone, ignore_errors=True)


# ── helpers ───────────────────────────────────────────────────────────────────

def _img(name: str) -> str:
    """Kubernetes/registry-safe image name for a service."""
    return re.sub(r"[^a-z0-9\-]", "-", (name or "app").lower()).strip("-") or "app"


def _clone_repo(repo_url: str, token: str) -> Optional[str]:
    if shutil.which("git") is None:
        return None
    dest = tempfile.mkdtemp(prefix="nephelix_src_")
    url = repo_url.strip()
    if token and url.startswith("https://github.com/"):
        url = url.replace("https://", f"https://{token}@", 1)
    if not url.endswith(".git"):
        url += ".git"
    try:
        p = subprocess.run(["git", "clone", "--depth", "1", url, dest],
                           capture_output=True, text=True, timeout=300)
        if p.returncode == 0:
            return dest
    except Exception:
        pass
    shutil.rmtree(dest, ignore_errors=True)
    return None


# Datastores that are NOT the provisioned Postgres — never overwrite their env.
_OTHER_DATASTORES = (
    "MONGO", "REDIS", "MYSQL", "MARIADB", "ELASTIC", "CASSANDRA", "RABBIT",
    "KAFKA", "MEMCACHE", "DYNAMO", "COSMOS", "SQLITE", "MSSQL",
)
# A key must look DB/Postgres-related before we touch it.
_DB_INDICATORS = ("DB", "DATABASE", "POSTGRES", "PG", "SQL")


def _db_value_for_key(key: str, db: dict[str, str]) -> Optional[str]:
    """Map an app env-var NAME to the right live Postgres value, or None to
    leave it untouched. Conservative: only fills clearly Postgres-related keys
    and never touches other datastores' vars."""
    k = key.upper()
    if any(o in k for o in _OTHER_DATASTORES):
        return None
    if not any(i in k for i in _DB_INDICATORS):
        return None
    if any(t in k for t in ("URL", "URI", "DSN", "CONNECTION")):
        return db.get("url") or None
    if "PASS" in k or k.endswith("PWD"):
        return db.get("password") or None
    if "HOST" in k or "SERVER" in k or "ADDR" in k:
        return db.get("host") or None
    if "PORT" in k:
        return db.get("port") or None
    if "USER" in k:
        return db.get("user") or None
    if "NAME" in k or k in ("POSTGRES_DB", "PGDATABASE", "DATABASE"):
        return db.get("dbname") or None
    return None


def _wire_db(manifest: str, db: dict[str, str]) -> str:
    """Fill the app's Secret/ConfigMap DB keys with the live Postgres values.

    The generated `app-secrets` Secret / `app-config` ConfigMap carry the app's
    real env-var names with EMPTY values; this injects the provisioned DB's
    host/port/user/password/name/URL into the matching keys so the app can
    actually connect. No-op when there are no DB values or no Secret/ConfigMap.
    """
    if not db or not any(db.values()):
        return manifest
    if "kind: Secret" not in manifest and "kind: ConfigMap" not in manifest:
        return manifest
    try:
        docs = [d for d in yaml.safe_load_all(manifest) if isinstance(d, dict)]
    except Exception:
        return manifest

    changed = False
    for doc in docs:
        kind = doc.get("kind")
        if kind == "Secret":
            sd = doc.setdefault("stringData", {})
            keys = set(sd) | set(doc.get("data") or {})
            for key in keys:
                v = _db_value_for_key(key, db)
                if v:
                    sd[key] = v
                    changed = True
        elif kind == "ConfigMap":
            data = doc.get("data")
            if isinstance(data, dict):
                for key in list(data):
                    v = _db_value_for_key(key, db)
                    if v:
                        data[key] = v
                        changed = True
    if not changed:
        return manifest
    return "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)


def _wire_explicit(manifest: str, secrets: dict[str, str]) -> str:
    """Fill EXACT-named keys in the app's Secret/ConfigMap with operator-supplied
    values — used for EXTERNAL dependencies (e.g. a MongoDB Atlas URI the user
    pasted). Unlike `_wire_db`, no pattern matching: only keys whose name matches
    a provided env var are set. No-op when there's nothing to wire."""
    if not secrets:
        return manifest
    if "kind: Secret" not in manifest and "kind: ConfigMap" not in manifest:
        return manifest
    try:
        docs = [d for d in yaml.safe_load_all(manifest) if isinstance(d, dict)]
    except Exception:
        return manifest
    changed = False
    for doc in docs:
        kind = doc.get("kind")
        if kind == "Secret":
            sd = doc.setdefault("stringData", {})
            keys = set(sd) | set(doc.get("data") or {})
            for key in keys:
                if key in secrets:
                    sd[key] = secrets[key]
                    changed = True
        elif kind == "ConfigMap":
            data = doc.get("data")
            if isinstance(data, dict):
                for key in list(data):
                    if key in secrets:
                        data[key] = secrets[key]
                        changed = True
    if not changed:
        return manifest
    return "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)


def _rewrite_images(manifest: str, services: set[str], acr_server: str) -> str:
    """Point each `image: <svc>:...` at the ACR-qualified image we pushed."""
    out = manifest
    for svc in services:
        out = re.sub(
            rf'(image:\s*)["\']?(?:[\w.\-/]*/)?{re.escape(svc)}:[\w.\-]+["\']?',
            rf'\g<1>{acr_server}/{svc}:latest',
            out,
        )
    return out


def _ensure_ingress_class(manifest: str) -> str:
    """Make sure each Ingress targets the nginx controller we installed.

    Operates per YAML document so it only touches Ingress objects — injecting
    `ingressClassName` into a Deployment's `spec:` (the first `spec:` in a
    multi-doc file) is rejected by the API server ("unknown field
    spec.ingressClassName").
    """
    if "kind: Ingress" not in manifest:
        return manifest
    parts = manifest.split("\n---")
    for i, doc in enumerate(parts):
        if "kind: Ingress" not in doc:
            continue
        if "ingressClassName" in doc:
            parts[i] = re.sub(r"ingressClassName:\s*\S+", "ingressClassName: nginx", doc)
        else:
            # Insert right after the Ingress's top-level `spec:` line.
            parts[i] = re.sub(r"(?m)^spec:[ \t]*$",
                              "spec:\n  ingressClassName: nginx", doc, count=1)
    return "\n---".join(parts)


def _wait_ingress_ip(kenv: dict[str, str], timeout: int) -> str:
    """Poll the ingress-nginx controller's external IP until it's assigned."""
    deadline = time.time() + timeout
    jp = "jsonpath={.status.loadBalancer.ingress[0].ip}"
    while time.time() < deadline:
        ok, out = _run([
            "kubectl", "get", "svc", "ingress-nginx-controller",
            "-n", "ingress-nginx", "-o", jp,
        ], kenv, 30)
        ip = (out or "").strip().strip("'\"")
        if ok and ip and ip.count(".") == 3:
            return ip
        time.sleep(10)
    return ""


def _http_ok(url: str, retries: int = 12) -> bool:
    """True if the URL answers with any HTTP status (app is serving)."""
    import urllib.request
    for _ in range(retries):
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=10) as r:
                if 200 <= r.status < 600:
                    return True
        except urllib.error.HTTPError:
            return True   # an HTTP error response still means it's serving
        except Exception:
            pass
        time.sleep(10)
    return False
