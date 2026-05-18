"""Phase 3: Config-file parser.

Complements AST/SCIP analysis by parsing structured config files that
declare deployment-relevant facts *outside* of source code:

  * Spring Boot: application[-{profile}].yml/yaml/properties,
    bootstrap[-{profile}].* — `server.port`, `management.*` endpoints,
    `spring.datasource.url`, `spring.redis.*`, `spring.kafka.*`,
    `spring.profiles.active`, …
  * Node.js: package.json → `scripts.{start,build,dev}`, `engines.node`,
    `main`, `type`
  * Python: pyproject.toml → `[project.scripts]`,
    `[tool.poetry.scripts]`, build-system, requires-python
  * Universal: .env / .env.example / .env.{development,production,local}
    → env-var inventory with example values (used by the secret/config
    classifier in Phase 5)
  * Heroku-style Procfile → `web:`, `worker:` start commands

Two-stage architecture:
  1. Sandbox-side `CONFIG_COLLECTOR_SCRIPT` walks each service for known
     config files (size-capped, depth-capped) and returns base64-encoded
     raw content.  Single round-trip per pipeline run, same `||...||`
     framing as ast_extractor.py / scip_indexer.py.
  2. Host-side `parse_config_facts()` parses each file with the proper
     library (yaml / json / tomllib) and emits structured facts.

Design choice for parsing on the host:
  * yaml/json/tomllib are stdlib or already-required deps of the backend.
  * Iteration on parser logic doesn't require an ACR rebuild.
  * Sandbox stays minimal — no extra deps just for parsing.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


# ── Sandbox-side collector ────────────────────────────────────────────────
CONFIG_COLLECTOR_SCRIPT = r'''
import os, sys, json, base64, traceback

REPO_ROOT = "/repo"
MAX_BYTES_PER_FILE = 100_000
MAX_FILES_PER_SERVICE = 40
MAX_DEPTH = 5  # enough for src/main/resources/application.yml (depth 3)

EXACT_NAMES = {
    "application.yml", "application.yaml", "application.properties",
    "bootstrap.yml",   "bootstrap.yaml",   "bootstrap.properties",
    "package.json",
    "pyproject.toml", "setup.cfg",
    "Procfile",
    ".env", ".env.example", ".env.local",
    ".env.development", ".env.production", ".env.test",
}

SKIP_DIRS = {
    "node_modules", "vendor", ".venv", "venv", ".git",
    "__pycache__", "target", "dist", "build", ".tox",
    ".next", ".nuxt", "site-packages", "out", "bin", "obj",
}

def _is_config_filename(fn):
    if fn in EXACT_NAMES:
        return True
    # Spring profile variants: application-dev.yml, bootstrap-prod.properties
    if (fn.startswith("application-") or fn.startswith("bootstrap-")) and (
        fn.endswith(".yml") or fn.endswith(".yaml") or fn.endswith(".properties")
    ):
        return True
    return False

def _collect(service_path, exclude_subdirs=None):
    """Walk service_path for config files.

    `exclude_subdirs`: top-level subdirectory names to skip — used when this
    service is a parent of another service (e.g. scanning `.` while
    `frontend` is its own service); without exclusion we'd grab
    `frontend/package.json` here AND in the dedicated frontend scan.
    """
    exclude_subdirs = set(exclude_subdirs or [])
    files = {}
    seen = 0
    for dp, dns, fns in os.walk(service_path):
        rel_dp = os.path.relpath(dp, service_path)
        depth = 0 if rel_dp == "." else len(rel_dp.split(os.sep))
        if depth > MAX_DEPTH:
            dns[:] = []
            continue
        # At the top level apply exclusions; nested levels just do the
        # normal SKIP_DIRS + hidden filter.
        if rel_dp == ".":
            dns[:] = [d for d in dns
                      if d not in SKIP_DIRS
                      and not d.startswith(".")
                      and d not in exclude_subdirs]
        else:
            dns[:] = [d for d in dns
                      if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            if not _is_config_filename(fn):
                continue
            p = os.path.join(dp, fn)
            try:
                sz = os.path.getsize(p)
                if sz > MAX_BYTES_PER_FILE:
                    continue
                with open(p, "rb") as f:
                    content = f.read()
                rel = os.path.relpath(p, service_path).replace(os.sep, "/")
                files[rel] = base64.b64encode(content).decode()
                seen += 1
                if seen >= MAX_FILES_PER_SERVICE:
                    return files
            except OSError:
                continue
    return files

def main():
    if len(sys.argv) < 2:
        service_paths = []
    else:
        try:
            service_paths = json.loads(base64.b64decode(sys.argv[1]).decode())
        except Exception:
            service_paths = []

    out = {"services": {}}
    # Compute per-service exclusions so a parent service (e.g. `.`) doesn't
    # collect config files that live in a child service's subtree (frontend).
    normalized = [(sp, "" if sp in ("", ".") else sp.strip("/")) for sp in service_paths]
    for sp, sp_norm in normalized:
        key = sp or "."
        full = REPO_ROOT if sp in ("", ".") else os.path.join(REPO_ROOT, sp_norm)
        if not os.path.isdir(full):
            out["services"][key] = {"error": "not a directory: " + full, "files": {}}
            continue

        exclusions = []
        for other, other_norm in normalized:
            if not other_norm or other_norm == sp_norm:
                continue
            if sp_norm == "":
                exclusions.append(other_norm.split("/")[0])
            elif other_norm.startswith(sp_norm + "/"):
                rel = other_norm[len(sp_norm) + 1:]
                exclusions.append(rel.split("/")[0])

        files = _collect(full, exclude_subdirs=exclusions)
        out["services"][key] = {
            "files": files,
            "files_seen": sorted(files.keys()),
            "excluded_subdirs": exclusions,
        }

    with open("/tmp/config_output.json", "wb") as _f:
        _f.write(json.dumps(out, ensure_ascii=False).encode())
    sys.stdout.write("||CONFIG_OUTPUT=/tmp/config_output.json||\n")

try:
    main()
except Exception:
    tb = traceback.format_exc()
    err_doc = {"services": {}, "fatal_error": tb[:4000]}
    try:
        with open("/tmp/config_output.json", "wb") as _f:
            _f.write(json.dumps(err_doc, ensure_ascii=False).encode())
        sys.stdout.write("||CONFIG_OUTPUT=/tmp/config_output.json||\n")
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
'''


# ── Host-side parsers ─────────────────────────────────────────────────────

# Common Spring keys we care about for synthesis.  Each maps to a tuple of
# (extractor-tag, parameters) so the walker can route values uniformly.
_DB_HINTS = {
    "postgres": "postgres", "postgresql": "postgres",
    "mysql": "mysql", "mariadb": "mysql",
    "mongodb": "mongo", "mongo": "mongo",
    "sqlite": "sqlite",
    "sqlserver": "sqlserver", "mssql": "sqlserver",
    "oracle": "oracle",
}


def _parse_value_placeholder(s: str) -> tuple[str | None, str | None]:
    """Parse `${X[:default]}` → (name, default_or_None).

    Returns (None, None) if `s` isn't a placeholder.  Leading/trailing
    whitespace and surrounding `${ }` are stripped.
    """
    if not isinstance(s, str):
        return None, None
    s = s.strip()
    if not (s.startswith("${") and s.endswith("}")):
        return None, None
    inner = s[2:-1]
    if ":" in inner:
        name, default = inner.split(":", 1)
        return name.strip(), default.strip()
    return inner.strip(), None


def _walk_yaml(obj: Any, prefix: str = ""):
    """Yield (dotted_key, value) pairs from a YAML/JSON-like nested dict.

    Lists are emitted whole at their key — Spring uses lists rarely
    (`management.endpoints.web.exposure.include` is `*` or a comma string)
    so the consumer can decide how to interpret.
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            yield from _walk_yaml(v, key)
    else:
        yield prefix, obj


def _properties_to_dict(text: str) -> dict:
    """Convert `a.b.c=val` lines to a nested dict shaped like YAML output."""
    root: dict = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        keys = k.strip().split(".")
        d = root
        for kk in keys[:-1]:
            existing = d.get(kk)
            if not isinstance(existing, dict):
                d[kk] = {}
            d = d[kk]
        d[keys[-1]] = v.strip()
    return root


def _detect_db_subtype(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.lower()
    for needle, sub in _DB_HINTS.items():
        if needle in u:
            return sub
    return None


def _add_unique_external(bucket: list, type_: str, subtype: str | None,
                         source: str, extra: dict | None = None) -> None:
    for s in bucket:
        if s.get("type") == type_ and s.get("subtype") == subtype:
            return
    rec = {"type": type_, "subtype": subtype, "source": source}
    if extra:
        rec.update(extra)
    bucket.append(rec)


def _parse_spring_config(text: str, source_name: str, is_yaml: bool) -> dict:
    out = {
        "ports": [],
        "env_refs": [],
        "external_services": [],
        "management": {},
        "profiles": [],
    }
    if is_yaml:
        try:
            import yaml  # type: ignore
            data = yaml.safe_load(text) or {}
        except Exception as e:
            logger.warning("config_parser: yaml load failed for %s: %r", source_name, e)
            return out
    else:
        data = _properties_to_dict(text)

    if not isinstance(data, dict):
        return out

    for key, val in _walk_yaml(data):
        if val is None:
            continue

        # ${VAR[:default]} placeholder?
        var_name, default = (None, None)
        if isinstance(val, str):
            var_name, default = _parse_value_placeholder(val)
        if var_name:
            out["env_refs"].append({
                "name": var_name, "default": default,
                "used_for": key, "source": source_name,
            })
            # Promote `${SERVER_PORT:8080}` → port 8080 with via_env tag.
            if default and key.endswith(".port") and default.isdigit():
                out["ports"].append({
                    "value": int(default), "source": source_name,
                    "key": key, "via_env": var_name,
                })
            continue

        # Concrete port values
        if key in ("server.port", "quarkus.http.port", "micronaut.server.port"):
            pv = _coerce_int(val)
            if pv is not None:
                out["ports"].append({"value": pv, "source": source_name, "key": key})
        elif key == "management.server.port":
            pv = _coerce_int(val)
            if pv is not None:
                out["management"]["health_port"] = pv
        elif key == "management.endpoints.web.exposure.include":
            if isinstance(val, list):
                out["management"]["endpoints_exposed"] = [str(x).strip() for x in val]
            else:
                out["management"]["endpoints_exposed"] = [
                    s.strip() for s in str(val).split(",") if s.strip()
                ]
        elif key == "management.endpoints.web.base-path":
            out["management"]["base_path"] = str(val)

        # External services
        elif key == "spring.datasource.url":
            sub = _detect_db_subtype(val)
            if sub:
                _add_unique_external(
                    out["external_services"], "database", sub, source_name,
                    {"url": str(val)[:200]},
                )
        elif key.startswith(("spring.redis.", "spring.data.redis.")):
            _add_unique_external(out["external_services"], "cache", "redis", source_name)
        elif key.startswith("spring.kafka."):
            _add_unique_external(out["external_services"], "messaging", "kafka", source_name)
        elif key.startswith("spring.rabbitmq."):
            _add_unique_external(out["external_services"], "messaging", "rabbitmq", source_name)
        elif key.startswith(("spring.data.mongodb.", "spring.mongodb.")):
            _add_unique_external(out["external_services"], "database", "mongo", source_name)
        elif key.startswith(("spring.elasticsearch.", "spring.data.elasticsearch.")):
            _add_unique_external(out["external_services"], "search", "elasticsearch", source_name)
        elif key.startswith("spring.cassandra."):
            _add_unique_external(out["external_services"], "database", "cassandra", source_name)
        elif key.startswith("spring.neo4j."):
            _add_unique_external(out["external_services"], "database", "neo4j", source_name)

        # Active profiles — useful for tagging which file's facts apply
        elif key in ("spring.profiles.active", "spring.profiles.default"):
            if isinstance(val, list):
                out["profiles"].extend(str(x) for x in val)
            else:
                out["profiles"].extend(
                    s.strip() for s in str(val).split(",") if s.strip()
                )

    return out


def _coerce_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None  # bool is a subclass of int in Python — exclude explicitly
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return int(s)
    return None


def _parse_dotenv(text: str) -> dict[str, str]:
    env_vars: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export "):]
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        # Strip a single layer of surrounding quotes
        if len(v) >= 2 and (
            (v.startswith('"') and v.endswith('"'))
            or (v.startswith("'") and v.endswith("'"))
        ):
            v = v[1:-1]
        env_vars[k] = v
    return env_vars


def _parse_package_json(text: str) -> dict:
    try:
        data = json.loads(text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "scripts": data.get("scripts") if isinstance(data.get("scripts"), dict) else {},
        "engines": data.get("engines") if isinstance(data.get("engines"), dict) else {},
        "main":    data.get("main") or "",
        "type":    data.get("type") or "commonjs",
        "name":    data.get("name") or "",
    }


def _parse_pyproject_toml(text: str) -> dict:
    try:
        import tomllib  # type: ignore  # Python 3.11+
        data = tomllib.loads(text)
    except Exception:
        try:
            import toml  # type: ignore  # fallback for older runtimes
            data = toml.loads(text)
        except Exception:
            return {}
    out: dict[str, Any] = {
        "scripts": {},
        "build_backend": "",
        "requires_python": "",
        "name": "",
    }
    proj = data.get("project") or {}
    if isinstance(proj, dict):
        out["name"] = proj.get("name", "") or ""
        out["requires_python"] = proj.get("requires-python", "") or ""
        if isinstance(proj.get("scripts"), dict):
            out["scripts"].update(proj["scripts"])
    bs = data.get("build-system") or {}
    if isinstance(bs, dict):
        out["build_backend"] = bs.get("build-backend", "") or ""
    poetry = (data.get("tool") or {}).get("poetry") or {}
    if isinstance(poetry, dict) and isinstance(poetry.get("scripts"), dict):
        out["scripts"].update(poetry["scripts"])
    return out


# Patterns for extracting port numbers from shell-style command strings
# (package.json#scripts, Procfile entries, etc.).  Ordered most-specific to
# least so the first match wins.
_PORT_FROM_CMD_PATTERNS = [
    # --port N / --port=N (most common: vite, next, fastapi run, etc.)
    re.compile(r"--port[=\s]+(\d{2,5})"),
    # -p N (Next.js, some node tools)
    re.compile(r"(?:^|\s)-p\s+(\d{2,5})\b"),
    # --bind <host>:N / -b <host>:N (gunicorn, uvicorn)
    re.compile(r"(?:--bind|--host-port|-b)\s+[^\s]*:(\d{2,5})"),
    # PORT=N inline env var
    re.compile(r"\bPORT=(\d{2,5})\b"),
    # Listen on N inside the cmd
    re.compile(r"listen[^\d]*?(\d{2,5})", re.IGNORECASE),
]

# Bare-launcher defaults — when no explicit port flag is given but we
# recognise the launcher, use its documented default.  The `(?![\w-])`
# lookahead is critical: plain `\bvite\b` would wrongly match `vite` inside
# `vite-plugin-react` because `\b` treats `-` as a word boundary.
_BND = r"(?![\w-])"  # "must NOT be followed by alphanumeric/_ or hyphen"
_LAUNCHER_DEFAULTS = [
    (re.compile(rf"\bfastapi\s+run{_BND}"),     8000),
    (re.compile(rf"\buvicorn{_BND}"),           8000),
    (re.compile(rf"\bgunicorn{_BND}"),          8000),
    (re.compile(rf"\bhypercorn{_BND}"),         8000),
    (re.compile(rf"\bdaphne{_BND}"),            8000),
    (re.compile(rf"\bnext\s+(?:start|dev){_BND}"), 3000),
    (re.compile(rf"\bnuxt\s+(?:start|dev){_BND}"), 3000),
    # `vite preview` → 4173 (Vite's preview-server default).
    (re.compile(rf"\bvite\s+preview{_BND}"),    4173),
    # `vite dev` / `vite serve` → 5173 (dev server).
    (re.compile(rf"\bvite\s+(?:dev|serve){_BND}"), 5173),
    # Bare `vite` → 5173, BUT only when not followed by a build-style
    # subcommand.  `vite build` / `vite optimize` etc. exit without
    # binding a port — must NOT match.
    (re.compile(rf"\bvite{_BND}(?!\s+(?:build|preview|optimize|clean)\b)"), 5173),
    (re.compile(rf"\brunserver{_BND}"),         8000),  # Django manage.py
    (re.compile(rf"\brails\s+server{_BND}"),    3000),
    (re.compile(rf"\bphoenix{_BND}"),           4000),
    (re.compile(rf"\bmix\s+phx\.server{_BND}"), 4000),
]


def _extract_port_from_command(cmd: Any) -> int | None:
    """Pull a port number out of a shell command string.

    Recognised forms:
        --port 8080          --port=8080
        -p 3000              (single-flag form)
        --bind 0.0.0.0:8000  -b :8000
        PORT=8080 ...        (inline env)
        listen 4000          (in `app.listen()`-flavoured strings)

    Falls back to launcher-implied defaults when nothing explicit is found:
        fastapi run → 8000   uvicorn → 8000   gunicorn → 8000
        next start → 3000    vite → 5173      runserver → 8000
    """
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    for pat in _PORT_FROM_CMD_PATTERNS:
        m = pat.search(cmd)
        if m:
            try:
                p = int(m.group(1))
                if 1 <= p <= 65535:
                    return p
            except ValueError:
                continue
    low = cmd.lower()
    for pat, port in _LAUNCHER_DEFAULTS:
        if pat.search(low):
            return port
    return None


def _parse_procfile(text: str) -> dict[str, str]:
    procs: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if ":" not in s:
            continue
        name, cmd = s.split(":", 1)
        procs[name.strip()] = cmd.strip()
    return procs


def parse_config_facts(raw_collect: dict) -> dict:
    """Transform sandbox-collected raw file contents into structured facts.

    Args:
        raw_collect: shape produced by `run_config_collect`:
            {"services": {"<path>": {"files": {"<rel>": "<b64>"}}}}
    Returns:
        {"services": {"<path>": {<structured facts dict>}}}
    """
    result: dict[str, Any] = {"services": {}}
    if not isinstance(raw_collect, dict):
        return result

    for svc, blob in (raw_collect.get("services") or {}).items():
        if not isinstance(blob, dict) or blob.get("error"):
            result["services"][svc] = {
                "error": (blob or {}).get("error") or "no data",
                "files_parsed": [], "files_skipped": [],
            }
            continue

        facts: dict[str, Any] = {
            "ports": [],
            "env_refs": [],            # Spring placeholder refs
            "env_examples": {},        # .env file values
            "external_services": [],
            "scripts": {},             # build / start / dev commands
            "management": {},          # Spring actuator info
            "profiles": [],
            "engines": {},             # Node engines.node etc.
            "build_backend": "",
            "runtime_version": "",
            "main_module": "",
            "procfile_entries": {},
            "files_parsed": [],
            "files_skipped": [],
        }

        for rel, b64 in (blob.get("files") or {}).items():
            try:
                text = base64.b64decode(b64).decode("utf-8", errors="replace")
            except Exception:
                facts["files_skipped"].append(rel)
                continue

            basename = rel.rsplit("/", 1)[-1]
            try:
                if (basename.startswith(("application", "bootstrap"))
                        and basename.endswith((".yml", ".yaml"))):
                    spring = _parse_spring_config(text, rel, is_yaml=True)
                    facts["ports"].extend(spring["ports"])
                    facts["env_refs"].extend(spring["env_refs"])
                    facts["external_services"].extend(spring["external_services"])
                    if spring["management"]:
                        facts["management"].update(spring["management"])
                    facts["profiles"].extend(spring["profiles"])
                elif (basename.startswith(("application", "bootstrap"))
                      and basename.endswith(".properties")):
                    spring = _parse_spring_config(text, rel, is_yaml=False)
                    facts["ports"].extend(spring["ports"])
                    facts["env_refs"].extend(spring["env_refs"])
                    facts["external_services"].extend(spring["external_services"])
                    if spring["management"]:
                        facts["management"].update(spring["management"])
                    facts["profiles"].extend(spring["profiles"])
                elif basename.startswith(".env"):
                    env = _parse_dotenv(text)
                    # First file wins (typically `.env` > `.env.example`).
                    # Iterate by file ordering, not by name preference.
                    for k, v in env.items():
                        facts["env_examples"].setdefault(k, v)
                elif basename == "package.json":
                    pj = _parse_package_json(text)
                    for k, v in (pj.get("scripts") or {}).items():
                        facts["scripts"].setdefault(k, v)
                    if pj.get("engines"):
                        facts["engines"].update(pj["engines"])
                    if pj.get("main") and not facts["main_module"]:
                        facts["main_module"] = pj["main"]
                    if not facts["runtime_version"] and pj.get("engines", {}).get("node"):
                        facts["runtime_version"] = pj["engines"]["node"]
                elif basename == "pyproject.toml":
                    pt = _parse_pyproject_toml(text)
                    for k, v in (pt.get("scripts") or {}).items():
                        facts["scripts"].setdefault(k, v)
                    if not facts["build_backend"] and pt.get("build_backend"):
                        facts["build_backend"] = pt["build_backend"]
                    if not facts["runtime_version"] and pt.get("requires_python"):
                        facts["runtime_version"] = pt["requires_python"]
                elif basename == "Procfile":
                    procs = _parse_procfile(text)
                    facts["procfile_entries"].update(procs)
                    if "web" in procs:
                        facts["scripts"].setdefault("start", procs["web"])
                else:
                    facts["files_skipped"].append(rel)
                    continue
                facts["files_parsed"].append(rel)
            except Exception as e:
                logger.warning("config_parser: %s while parsing %s: %r",
                               type(e).__name__, rel, e)
                facts["files_skipped"].append(rel)

        # Scan collected commands for port hints — but ONLY runtime-server
        # scripts.  Excluding build/test/lint scripts prevents false positives
        # like `"build": "tsc && vite build"` matching `vite` and returning
        # 5173 (which is Vite's *dev* port, not a port `vite build` binds —
        # it doesn't bind anything, it just compiles).
        # PRODUCTION runtime scripts only.  `dev` and `preview` are
        # local-developer servers (Vite dev=5173, preview=4173) — they
        # must NOT feed a deployment artifact's exposed_ports.  A frontend
        # that has a `build` step is deployed as static files behind
        # nginx; its real port comes from the Dockerfile EXPOSE (Step 9e),
        # not from `npm run dev`.
        _PROD_SCRIPT_NAMES = {
            "start", "serve", "run", "server",
            "web", "worker", "api", "app",
        }
        for _name, _cmd in (facts.get("scripts") or {}).items():
            if _name.lower() not in _PROD_SCRIPT_NAMES:
                continue
            _p = _extract_port_from_command(_cmd)
            if _p is not None:
                facts["ports"].append({
                    "value": _p, "source": f"script:{_name}", "key": _cmd[:80],
                })
        # Procfile entries are all runtime by convention (web, worker, etc.),
        # so we scan every entry without filtering.
        for _name, _cmd in (facts.get("procfile_entries") or {}).items():
            _p = _extract_port_from_command(_cmd)
            if _p is not None:
                facts["ports"].append({
                    "value": _p, "source": f"procfile:{_name}", "key": _cmd[:80],
                })

        # Dedupe ports by value (first occurrence wins so we keep
        # the most authoritative source).
        seen: set[int] = set()
        uniq: list[dict] = []
        for p in facts["ports"]:
            if p["value"] not in seen:
                seen.add(p["value"])
                uniq.append(p)
        facts["ports"] = uniq

        facts["profiles"] = list(dict.fromkeys(facts["profiles"]))

        result["services"][svc] = facts

    return result
