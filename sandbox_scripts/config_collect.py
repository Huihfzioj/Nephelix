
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

    `exclude_subdirs`: top-level subdirectory names to skip â€” used when this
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
