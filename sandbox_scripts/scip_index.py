
import os, sys, json, base64, gzip, subprocess, traceback, time, re

# scip_pb2 is generated at image build time from scip.proto and placed
# on PYTHONPATH (see Dockerfile.sandbox).
try:
    import scip_pb2  # type: ignore
    _SCIP_OK = True
    _SCIP_IMPORT_ERR = None
except Exception as _e:
    _SCIP_OK = False
    _SCIP_IMPORT_ERR = "{}: {}".format(type(_e).__name__, str(_e)[:200])

REPO_ROOT = "/repo"
INDEXER_TIMEOUT_SEC = 600  # 10 min cap per service

SKIP_DIRS = {
    "node_modules", "vendor", ".venv", "venv", ".git",
    "__pycache__", "target", "dist", "build", ".tox",
    ".next", ".nuxt", "site-packages", "out", "bin", "obj",
}

# SymbolRole bit constants from scip.proto.  Defined locally because the
# generated enum is namespaced and we want to be defensive against version
# drift.  Definition=1, Import=2, WriteAccess=4, ReadAccess=8, etc.
_ROLE_DEFINITION = 1
_ROLE_IMPORT     = 2
_ROLE_WRITE      = 4
_ROLE_READ       = 8


def _detect_lang(service_path, exclude_subdirs=None, debug=None):
    """Pick the indexer based on majority file extension.

    `exclude_subdirs`: top-level subdirectory names to skip.  Used when a
    service path is a parent of other service paths (e.g. scanning `.` while
    `frontend` is its own service) â€” without exclusion the root walker would
    double-count files and bias language detection toward whichever child
    has the most files.

    `debug`: if a dict is passed, populates `lang_counts` and `sample_dirs`
    so the caller can surface diagnostic info in the run output.
    """
    exclude_subdirs = set(exclude_subdirs or [])
    # `csharp` is detected for diagnostic visibility but routed to a no-op
    # indexer (scip-csharp doesn't exist as a maintained tool).  Marking
    # it explicitly is better than mis-classifying as null — keeps the
    # service in the per-service diagnostic log so the operator sees
    # "C# not supported" rather than "no recognized source files".
    counts = {"python": 0, "typescript": 0, "go": 0, "java": 0, "csharp": 0}
    sample_files = {"typescript": [], "python": [], "go": [], "java": [], "csharp": []}
    walked_dirs = []
    for dp, dns, fns in os.walk(service_path):
        rel = os.path.relpath(dp, service_path)
        # Apply exclusions only at the top level â€” exclude_subdirs is a list
        # of immediate children, not nested paths.
        if rel == ".":
            dns[:] = [d for d in dns
                      if d not in SKIP_DIRS
                      and not d.startswith(".")
                      and d not in exclude_subdirs]
            walked_dirs = list(dns)  # top-level dirs being walked
        else:
            dns[:] = [d for d in dns
                      if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            bucket = None
            if ext == ".py":
                bucket = "python"
            elif ext in (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx"):
                bucket = "typescript"
            elif ext == ".go":
                bucket = "go"
            elif ext == ".java":
                bucket = "java"
            elif ext in (".cs", ".csx"):
                bucket = "csharp"
            if bucket:
                counts[bucket] += 1
                if len(sample_files[bucket]) < 5:
                    sample_files[bucket].append(
                        os.path.relpath(os.path.join(dp, fn), service_path)
                    )
    if debug is not None:
        debug["lang_counts"]  = dict(counts)
        debug["sample_files"] = sample_files
        debug["top_dirs"]     = walked_dirs
    # Pick the language with the most files, if nonzero.
    lang, n = max(counts.items(), key=lambda kv: kv[1])
    return lang if n > 0 else None


# ── Dep install (must run BEFORE _run_indexer) ──────────────────────────────
#
# scip-python / scip-go / scip-java / scip-typescript resolve external
# symbols by looking at the packages that are actually INSTALLED — pip's
# site-packages, GOPATH/pkg/mod, Maven's local repo, node_modules.
# Without that, every external import comes back as an unresolved name
# and the indexer's `external_packages` set stays nearly empty.  For
# microservices-demo this produced files_indexed=12 across 12 services
# (vs the ground truth of dozens of files per service) and own_package
# was detectable in only 1 of 12 services — cascading into every
# downstream cross-service edge detector returning zero.
#
# Per-language strategy:
#   Python: pip install -r requirements.txt / pyproject.toml deps into
#           a per-service dir; PYTHONPATH passed to scip-python.
#   Go:     go mod download (uses GOPATH/pkg/mod, no extra path needed).
#   Java:   mvn dependency:resolve (uses ~/.m2/repository).
#   Node:   npm install --omit=dev for scip-typescript.
#
# Aggressive timeouts because the sandbox-side budget is bounded; if a
# language install times out, the indexer runs anyway and produces a
# partial index — better than no index.

_DEP_INSTALL_TIMEOUTS = {
    "python":     90,
    "go":         90,
    "java":       240,
    "typescript": 180,
}


def _install_deps(lang, service_path):
    """Install language deps for a service before running the SCIP indexer.

    Returns (extra_env_overrides_dict_or_none, duration_ms, summary_str).
    `extra_env_overrides` is merged into the env passed to scip-* below
    (e.g. PYTHONPATH for Python).  None means no overrides needed.
    """
    t0 = time.time()
    timeout = _DEP_INSTALL_TIMEOUTS.get(lang, 60)

    if lang == "python":
        req = os.path.join(service_path, "requirements.txt")
        pyproject = os.path.join(service_path, "pyproject.toml")
        setup_py = os.path.join(service_path, "setup.py")
        target = os.path.join(service_path, ".scip_pyenv")
        cmd = None
        if os.path.isfile(req):
            cmd = ["pip", "install", "--quiet", "--no-warn-script-location",
                   "--no-deps", "--target", target, "-r", req]
        elif os.path.isfile(pyproject):
            cmd = ["pip", "install", "--quiet", "--no-warn-script-location",
                   "--no-deps", "--target", target, service_path]
        elif os.path.isfile(setup_py):
            cmd = ["pip", "install", "--quiet", "--no-warn-script-location",
                   "--no-deps", "--target", target, service_path]
        if cmd is None:
            return None, int((time.time() - t0) * 1000), "no-pyreq"
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout)
            ms = int((time.time() - t0) * 1000)
            if r.returncode != 0:
                return None, ms, "pip exit {}: {}".format(
                    r.returncode,
                    (r.stderr or b"")[-200:].decode("utf-8", "replace"),
                )
            return ({"PYTHONPATH": target},
                    ms, "pip ok (target={})".format(target))
        except subprocess.TimeoutExpired:
            return None, int((time.time() - t0) * 1000), \
                "pip timeout ({}s)".format(timeout)
        except FileNotFoundError:
            return None, int((time.time() - t0) * 1000), "pip not found"

    if lang == "go":
        gomod = os.path.join(service_path, "go.mod")
        if not os.path.isfile(gomod):
            return None, int((time.time() - t0) * 1000), "no-gomod"
        try:
            # GOTOOLCHAIN=auto: Go 1.21+ supports auto-fetch of the
            # toolchain version a `go.mod` requires.  Without this,
            # microservices-demo (which requires Go 1.25) errors with
            # "go.mod requires go >= 1.25.0 (running go 1.21.10;
            # GOTOOLCHAIN)" and dep download fails.  Auto lets Go pull
            # the right toolchain on demand from go.dev/dl/.
            go_env = dict(os.environ)
            go_env["GOTOOLCHAIN"] = "auto"
            r = subprocess.run(
                ["go", "mod", "download"],
                capture_output=True, timeout=timeout, cwd=service_path,
                env=go_env,
            )
            ms = int((time.time() - t0) * 1000)
            if r.returncode != 0:
                return None, ms, "go mod exit {}: {}".format(
                    r.returncode,
                    (r.stderr or b"")[-200:].decode("utf-8", "replace"),
                )
            # Propagate GOTOOLCHAIN so scip-go uses the same auto-fetched
            # toolchain.  Without this, scip-go would error out again
            # even after `go mod download` succeeded.
            return {"GOTOOLCHAIN": "auto"}, ms, "go mod download ok"
        except subprocess.TimeoutExpired:
            return None, int((time.time() - t0) * 1000), \
                "go mod timeout ({}s)".format(timeout)
        except FileNotFoundError:
            return None, int((time.time() - t0) * 1000), "go not found"

    if lang == "java":
        pom = os.path.join(service_path, "pom.xml")
        gradle = os.path.join(service_path, "build.gradle")
        gradle_kts = os.path.join(service_path, "build.gradle.kts")
        try:
            if os.path.isfile(pom):
                r = subprocess.run(
                    ["mvn", "-q", "-B", "-DskipTests=true",
                     "dependency:resolve"],
                    capture_output=True, timeout=timeout, cwd=service_path,
                )
            elif os.path.isfile(gradle) or os.path.isfile(gradle_kts):
                # Strongly prefer ./gradlew — fresh clones often lose the
                # executable bit, so chmod it first.  System `gradle` is
                # NOT installed in the sandbox image (we ship Maven only),
                # so falling back to `gradle` produces ENOENT.
                gw = os.path.join(service_path, "gradlew")
                if os.path.isfile(gw):
                    try:
                        os.chmod(gw, 0o755)
                    except OSError:
                        pass
                    cmd = ["bash", gw, "--quiet", "--no-daemon", "dependencies"]
                else:
                    cmd = ["mvn", "-q", "-B", "-DskipTests=true",
                           "dependency:resolve"]  # last-resort
                r = subprocess.run(
                    cmd,
                    capture_output=True, timeout=timeout, cwd=service_path,
                )
            else:
                return None, int((time.time() - t0) * 1000), "no-javaproj"
            ms = int((time.time() - t0) * 1000)
            if r.returncode != 0:
                return None, ms, "mvn/gradle exit {}: {}".format(
                    r.returncode,
                    (r.stderr or b"")[-200:].decode("utf-8", "replace"),
                )
            return None, ms, "java deps ok"
        except subprocess.TimeoutExpired:
            return None, int((time.time() - t0) * 1000), \
                "java deps timeout ({}s)".format(timeout)
        except FileNotFoundError as exc:
            return None, int((time.time() - t0) * 1000), \
                "java toolchain missing: {}".format(exc)

    if lang == "typescript":
        pkg = os.path.join(service_path, "package.json")
        if not os.path.isfile(pkg):
            return None, int((time.time() - t0) * 1000), "no-package.json"
        # Skip if node_modules already populated (covers fixture repos
        # that vendor their deps).
        if os.path.isdir(os.path.join(service_path, "node_modules")):
            return None, int((time.time() - t0) * 1000), \
                "node_modules already present"
        try:
            r = subprocess.run(
                ["npm", "install", "--silent", "--omit=dev",
                 "--no-audit", "--no-fund", "--ignore-scripts"],
                capture_output=True, timeout=timeout, cwd=service_path,
            )
            ms = int((time.time() - t0) * 1000)
            if r.returncode != 0:
                return None, ms, "npm exit {}: {}".format(
                    r.returncode,
                    (r.stderr or b"")[-200:].decode("utf-8", "replace"),
                )
            return None, ms, "npm install ok"
        except subprocess.TimeoutExpired:
            return None, int((time.time() - t0) * 1000), \
                "npm timeout ({}s)".format(timeout)
        except FileNotFoundError:
            return None, int((time.time() - t0) * 1000), "npm not found"

    return None, int((time.time() - t0) * 1000), "lang={}".format(lang)


def _run_indexer(lang, service_path, extra_env=None):
    """Invoke scip-<lang>; return (scip_file_path, stderr_summary, duration_ms)."""
    out_scip = os.path.join(service_path, "index.scip")
    # Remove stale index so we don't read the previous run.
    try:
        os.remove(out_scip)
    except OSError:
        pass

    # All scip-* indexers behave most reliably when run from the project
    # root via `cwd`.  Their `--cwd` / `--project-root` flags aren't all
    # uniform: scip-typescript silently ignores `--cwd` (was the cause of
    # `missing tsconfig.json` errors with no actual missing file).
    if lang == "python":
        # `--project-name` becomes the canonical SCIP package name for the
        # service's symbols.  Hardcoding "service" made every Python svc
        # appear to "own" the package called "service", breaking Shape D
        # (cross-service type imports) because owners aren't unique.  Use
        # the service directory's basename instead — so emailservice ends
        # up as `emailservice`, recommendationservice as `recommendationservice`,
        # etc.  Falls back to "service" only for unnamed root scans.
        _proj = os.path.basename(service_path.rstrip("/")) or "service"
        cmd = ["scip-python", "index", "--project-name", _proj,
               "--output", out_scip]
    elif lang == "typescript":
        cmd = ["scip-typescript", "index", "--output", out_scip]
    elif lang == "go":
        cmd = ["scip-go", "--output", out_scip]
    elif lang == "java":
        cmd = ["scip-java", "index", "--output", out_scip]
    elif lang == "csharp":
        # scip-csharp doesn't exist as a maintained tool.  Surface this
        # clearly so the operator can see the gap rather than a generic
        # "unsupported" message that gets lost.
        return None, "csharp_no_indexer: scip-csharp not available", 0
    else:
        return None, "unsupported language: " + str(lang), 0

    # For pure-JS projects, scip-typescript needs a tsconfig.json
    # SPECIFICALLY — it ignores jsconfig.json (confirmed empirically:
    # currencyservice + paymentservice failed with `missing tsconfig.json`
    # despite the auto-created jsconfig).  Generate a minimal tsconfig
    # with allowJs/checkJs=false so the indexer treats the JS files as
    # source.  Clean up afterwards so the workspace is unchanged.
    created_config = None
    if lang == "typescript":
        tsconfig = os.path.join(service_path, "tsconfig.json")
        jsconfig = os.path.join(service_path, "jsconfig.json")
        if not os.path.isfile(tsconfig) and not os.path.isfile(jsconfig):
            try:
                # Write tsconfig.json (was jsconfig.json — see comment above).
                with open(tsconfig, "w") as _f:
                    _f.write(json.dumps({
                        "compilerOptions": {
                            "allowJs": True,
                            "checkJs": False,
                            "target": "es2020",
                            "module": "commonjs",
                            "moduleResolution": "node",
                            "esModuleInterop": True,
                            "skipLibCheck": True,
                            "resolveJsonModule": True,
                        },
                        "include": [
                            "**/*.js", "**/*.jsx", "**/*.cjs", "**/*.mjs",
                            "**/*.ts", "**/*.tsx",
                        ],
                        "exclude": ["node_modules", "dist", "build", "coverage"],
                    }))
                created_config = tsconfig
            except OSError:
                pass

    # Merge optional extra env (e.g. PYTHONPATH from _install_deps).
    indexer_env = None
    if extra_env:
        indexer_env = dict(os.environ)
        for k, v in extra_env.items():
            if k == "PYTHONPATH" and "PYTHONPATH" in indexer_env:
                indexer_env[k] = v + ":" + indexer_env["PYTHONPATH"]
            else:
                indexer_env[k] = v

    t0 = time.time()
    try:
        r = subprocess.run(
            cmd, capture_output=True, timeout=INDEXER_TIMEOUT_SEC,
            cwd=service_path, env=indexer_env,
        )
        ms = int((time.time() - t0) * 1000)
        if r.returncode != 0 and not os.path.isfile(out_scip):
            err = (r.stderr or b"").decode("utf-8", errors="replace")
            return None, "exit {}: {}".format(r.returncode, err[:400]), ms
        if not os.path.isfile(out_scip):
            return None, "no .scip output", ms
        return out_scip, None, ms
    except subprocess.TimeoutExpired:
        return None, "indexer timeout ({}s)".format(INDEXER_TIMEOUT_SEC), \
               int((time.time() - t0) * 1000)
    except FileNotFoundError as e:
        return None, "indexer not found: {}".format(e), 0
    finally:
        if created_config:
            try:
                os.remove(created_config)
            except OSError:
                pass


def _ext_package(symbol_str):
    """Extract the external package name from a SCIP symbol string.

    SCIP symbol format (per spec):
        <scheme> ' ' <manager> ' ' <package_name> ' ' <version> ' ' <descriptor>+
    Example:
        'scip-python python fastapi 0.100.0 fastapi/__init__.py FastAPI#'

    A local (in-project) symbol uses '.' as the package version.  We use that
    convention: package version == '.' (or '' or 'local') â†’ internal.
    """
    parts = symbol_str.split(" ")
    if len(parts) < 5:
        return None
    scheme, _manager, package, version = parts[0], parts[1], parts[2], parts[3]
    if not scheme.startswith("scip-"):
        return None
    if package in (".", "local", "", "$root") or version in (".", "local"):
        return None  # internal
    return package


def _is_internal(symbol_str):
    parts = symbol_str.split(" ")
    if len(parts) < 5:
        return False
    package, version = parts[2], parts[3]
    return package in (".", "local", "", "$root") or version in (".", "local")


# ── Cross-service edge signals (Shape A — RPC client stubs) ─────────────────
#
# SCIP resolves typed-symbol references at index time.  For every external
# symbol reference in a service, we can read the trailing class/type name
# and filter for generated-RPC-client naming conventions:
#
#   Python: ProductCatalogServiceStub   (gRPC code-gen suffix)
#   Go    : ProductCatalogServiceClient (gRPC code-gen suffix)
#   Java  : ProductCatalogServiceGrpc   (gRPC code-gen suffix)
#   Twirp : ProductCatalogServiceTwirpClient
#   Connect: ProductCatalogServiceConnectClient
#
# When emailservice imports `ProductCatalogServiceStub`, that type exists
# for exactly one reason: to talk to productcatalogservice.  The agent
# host doesn't need to know the runtime address (which is what semgrep
# can't recover from variable references) — the typed-client import IS
# the edge signal.  Output is a deduplicated list of class names per
# service, ~few hundred bytes max even for the busiest service — well
# under the WS corruption envelope that forced the summary-to-count
# compromise for the full graph.
_RPC_CLIENT_SUFFIX_RE = re.compile(
    r"^[A-Z][A-Za-z0-9]+(?:Service)?"
    r"(?:Stub|Client|Grpc|TwirpClient|ConnectClient|ServiceProxy)$"
)


def _symbol_descriptor_name(symbol_str):
    """Return the last class-like descriptor name of a SCIP symbol, or None.

    SCIP descriptors are slash-separated (`pkg/sub/ClassName#methodName().`).
    The kind suffix is one of `#` (type), `.` (term/var), `()` (function),
    `[]` (type parameter).  We strip that and return the bare name when it
    starts with an upper-case letter (class-like).
    """
    if not symbol_str:
        return None
    parts = symbol_str.split(" ", 4)
    if len(parts) < 5:
        return None
    descriptors = parts[4]
    # Walk path segments from rightmost so we get the most specific name.
    for seg in reversed(descriptors.split("/")):
        bare = re.split(r"[#.()\[\]]", seg, maxsplit=1)[0]
        if bare and bare[0:1].isupper():
            return bare
    return None


def _is_rpc_client_symbol(name):
    """True if `name` (a SCIP class-descriptor) matches a generated-RPC-
    client naming convention.  Matches drive Shape-A cross-service edges
    in the host resolver."""
    return bool(name and _RPC_CLIENT_SUFFIX_RE.match(name))


def _occ_role_has(occ, role_bit):
    return (occ.symbol_roles & role_bit) == role_bit


def _enclosing_def(occ, sorted_defs):
    """Find the nearest enclosing definition (function/method/class) for
    an occurrence, using its file's sorted_defs list.

    `sorted_defs` is a list of (start_line, end_line, symbol, kind) sorted
    by start_line ascending.  We return the smallest range that contains
    occ's line.  If none, return None.
    """
    if not occ.range:
        return None
    occ_line = occ.range[0]  # range is [start_line, start_col, end_line[, end_col]]
    best = None
    best_span = None
    for (sl, el, sym, kind) in sorted_defs:
        if sl <= occ_line <= el:
            span = el - sl
            if best is None or span < best_span:
                best = (sym, kind)
                best_span = span
    return best


# SCIP SymbolKind values for "function-like" definitions (per scip.proto).
# In practice scip-python and scip-typescript emit kind=0 (Unspecified) for
# every symbol, so this filter is useless â€” we fall back to descriptor
# parsing via _is_fn_symbol() below.  Kept for languages/indexers that DO
# populate kind correctly (scip-go, scip-java often do).
_FN_KINDS = {9, 17, 18, 27, 46, 49, 53, 66, 67, 68, 69, 70, 71, 77}


def _is_fn_symbol(sym):
    """Function/method check based on SCIP descriptor syntax.

    SCIP descriptors encode kind at the end:
        foo().     â†’ method or function  (parens)
        foo(disambiguator).
        Bar#       â†’ type/class
        var.       â†’ term/variable
        ns/        â†’ namespace
        [T]        â†’ type parameter

    We accept any symbol whose last descriptor contains '()' â€” that's the
    universal "function-like" signal that works across all scip-* indexers,
    independent of whether they fill SymbolInformation.kind.
    """
    if not sym:
        return False
    # Look at the last whitespace-separated token (the descriptor chain).
    # Methods end with `).` or `)` â€” check both.
    last = sym.rsplit(" ", 1)[-1]
    return "(" in last and ")" in last


def _parse_scip(scip_path):
    idx = scip_pb2.Index()
    with open(scip_path, "rb") as f:
        idx.ParseFromString(f.read())

    docs = list(idx.documents)

    # Pass 1: build sym_to_file + auto-detect own project package + collect
    # def ranges for enclosing-function lookup.
    #
    # IMPORTANT: scip-python and scip-typescript emit Definition occurrences
    # whose `range` covers only the function/method NAME, not its body.
    # So a Read occurrence at the call site (deep in the body) won't be
    # found by the naive "smallest range containing this line" search.
    # We work around this by extending each function/method definition's
    # range to span until the start of the NEXT definition in the same
    # file (best-effort body inference from sibling boundaries).
    sym_to_file = {}
    file_defs_sorted = {}
    sym_kind = {}
    kind_stats = {}
    own_packages_count = {}

    for d in docs:
        # Collect (def_line, end_col_or_line, symbol, kind) per definition.
        raw_defs = []
        for occ in d.occurrences:
            if _occ_role_has(occ, _ROLE_DEFINITION):
                sym_to_file[occ.symbol] = d.relative_path
                pkg = _ext_package(occ.symbol)
                if pkg:
                    own_packages_count[pkg] = own_packages_count.get(pkg, 0) + 1
        for si in d.symbols:
            sym_kind[si.symbol] = si.kind
            kind_stats[si.kind] = kind_stats.get(si.kind, 0) + 1
            for occ in d.occurrences:
                if occ.symbol == si.symbol and _occ_role_has(occ, _ROLE_DEFINITION):
                    if occ.range and len(occ.range) >= 1:
                        sl = occ.range[0]
                        # scip-* tools typically emit a 1-line name range.
                        # Use start line; end is patched below.
                        raw_defs.append([sl, sl, si.symbol, si.kind])
                    break

        # Sort by start line and patch end-of-range to span until the next
        # def's start line.  This gives us approximate body ranges good
        # enough for "what function contains line X" lookups.
        raw_defs.sort(key=lambda x: x[0])
        for i, rec in enumerate(raw_defs):
            if i + 1 < len(raw_defs):
                next_start = raw_defs[i + 1][0]
                if next_start > rec[0]:
                    rec[1] = next_start - 1
            else:
                # Last def in file â€” pretend it extends to a large line number.
                rec[1] = 10_000_000

        # Re-sort by start so _enclosing_def's narrowness check works correctly.
        raw_defs.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        file_defs_sorted[d.relative_path] = [
            (r[0], r[1], r[2], r[3]) for r in raw_defs
        ]

    own_package = None
    if own_packages_count:
        own_package = max(own_packages_count.items(), key=lambda kv: kv[1])[0]

    import_graph = {}      # rel_path â†’ set of rel_paths it imports
    external_refs = {}     # rel_path â†’ set of external package names
    call_graph = {}        # caller_symbol â†’ set of callee_symbols
    cloud_sites = []
    # Shape-A cross-service signal: every external symbol whose class-
    # descriptor name matches an RPC-client naming convention.  Keyed
    # by name to dedupe across files; the file/line of first occurrence
    # is preserved for the host to construct CodeReferences.
    rpc_client_refs = {}   # class_name â†’ {first_file, first_line, package}
    # Shape-B/D cross-service signal: every CLASS-LIKE external symbol
    # grouped by its source package.  The host correlates the package
    # against {service.code_analysis.own_package} to map "this service
    # imports a type from another service's package tree" → an edge.
    # Captures monorepo-internal type sharing (Shape B — `from
    # users.models import User` where `users/` lives in src/userservice/)
    # and cross-service SDK package imports (Shape D — emailservice
    # imports `checkoutservice/protos`).  Class-level granularity lets
    # the host show WHICH types are shared as edge evidence; package-
    # level matching gives the actual edge.
    foreign_class_refs = {}  # package â†’ set of class_names referenced
    role_stats = {"definition": 0, "import": 0, "read": 0, "write": 0,
                  "other": 0, "total": 0}

    # Pass 2: walk every non-Definition occurrence and resolve.
    # IMPORTANT: scip-python and scip-typescript don't reliably set the
    # Import role bit â€” most "import" references show up with no role flags
    # or with Read role.  We therefore IGNORE the role bit and classify by
    # symbol resolution: if the referenced symbol is defined in another
    # internal file â†’ that's an import edge; if it's external â†’ external
    # package ref.
    for d in docs:
        rel = d.relative_path
        imps = set()
        exts = set()
        sorted_defs = file_defs_sorted.get(rel, [])

        for occ in d.occurrences:
            role_stats["total"] += 1
            roles = occ.symbol_roles
            if roles & _ROLE_DEFINITION:
                role_stats["definition"] += 1
                continue  # skip our own defs
            if roles & _ROLE_IMPORT:
                role_stats["import"] += 1
            elif roles & _ROLE_READ:
                role_stats["read"] += 1
            elif roles & _ROLE_WRITE:
                role_stats["write"] += 1
            else:
                role_stats["other"] += 1

            sym = occ.symbol

            # Primary internal test: do we have a Definition for this symbol
            # somewhere in OUR docs?  This is more reliable than
            # _is_internal() â€” scip-python labels internal symbols with
            # --project-name instead of the spec's "." marker, so the spec
            # check would mark them external.
            target = sym_to_file.get(sym)
            if target:
                if target != rel:
                    imps.add(target)
                # Call graph: any function-like sym referenced from inside
                # another function-like def.  Descriptor-based check works
                # across all indexers (kind field is often unreliable).
                if _is_fn_symbol(sym) or sym_kind.get(sym) in _FN_KINDS:
                    enc = _enclosing_def(occ, sorted_defs)
                    if enc and (_is_fn_symbol(enc[0]) or enc[1] in _FN_KINDS):
                        call_graph.setdefault(enc[0], set()).add(sym)
            else:
                pkg = _ext_package(sym)
                # Skip our own project's package name (auto-detected above) â€”
                # references to internal symbols whose Definition we didn't
                # see (rare edge case, e.g. symbols defined in __init__.py).
                if pkg and pkg != own_package:
                    exts.add(pkg)
                    prov = _cloud_provider(pkg)
                    if prov:
                        enc = _enclosing_def(occ, sorted_defs)
                        cloud_sites.append({
                            "provider": prov, "symbol": sym, "file": rel,
                            "line": occ.range[0] + 1 if occ.range else 0,
                            "caller": enc[0] if enc else None,
                        })
                    # Shape-A: filter for RPC-client class names.  Dedup
                    # by class name across files — the host doesn't need
                    # every call site, just "did service X import the
                    # ProductCatalogServiceStub type?".
                    _class_name = _symbol_descriptor_name(sym)
                    if _class_name and _is_rpc_client_symbol(_class_name):
                        if _class_name not in rpc_client_refs:
                            rpc_client_refs[_class_name] = {
                                "file":    rel,
                                "line":    occ.range[0] + 1 if occ.range else 0,
                                "package": pkg,
                            }
                    # Shape-B/D: every class-like (capitalised first char)
                    # external symbol, grouped by its source package.
                    # Filtering to class-like names alone keeps the
                    # payload tight — function/method refs would explode
                    # the dict size by 10-50× and rarely encode the
                    # service-ownership signal anyway.  Same descriptor
                    # extractor as Shape A; the suffix filter is what
                    # differentiates them.
                    if _class_name and _class_name[0:1].isupper():
                        foreign_class_refs.setdefault(pkg, set()).add(_class_name)

        import_graph[rel] = sorted(imps)
        external_refs[rel] = sorted(exts)

    # Dedup cloud sites (one entry per provider+caller+file is enough;
    # downstream consumers don't need duplicate identical sites).
    seen_sites = set()
    uniq_sites = []
    for s in cloud_sites:
        key = (s.get("provider"), s.get("caller"), s.get("file"), s.get("symbol"))
        if key in seen_sites:
            continue
        seen_sites.add(key)
        uniq_sites.append(s)

    # Top-10 most-common kinds â€” tells us at a glance whether the indexer
    # is emitting Function (17), Method (27), Class (7), etc.
    top_kinds = sorted(kind_stats.items(), key=lambda x: -x[1])[:10]

    return {
        "import_graph":         import_graph,
        "external_refs":        external_refs,
        "call_graph":           {k: sorted(v) for k, v in call_graph.items()},
        "cloud_sdk_call_sites": uniq_sites,
        # Shape-A cross-service edge signal: per-class first-occurrence info.
        "rpc_client_refs":      rpc_client_refs,
        # Shape-B/D cross-service edge signal: every class-like external
        # symbol grouped by its source package.  Host correlates each
        # package against {service.own_package} to derive edges.
        # Sets serialised as sorted lists for JSON.
        "foreign_class_refs":   {p: sorted(cs) for p, cs in foreign_class_refs.items()},
        "files_indexed":        len(docs),
        "role_stats":           role_stats,
        "kind_stats":           dict(top_kinds),
        "own_package":          own_package,
    }


def _cloud_provider(pkg):
    if not pkg:
        return None
    p = pkg.lower()
    if p in ("boto3", "botocore", "aioboto3") or "aws-sdk" in p or p.startswith("@aws-sdk"):
        return "aws"
    if "aws-sdk-go" in p:
        return "aws"
    # Java AWS SDKs: software.amazon.awssdk (v2), com.amazonaws (v1)
    if p.startswith("software.amazon.awssdk") or p.startswith("com.amazonaws"):
        return "aws"
    if p.startswith("@google-cloud") or p.startswith("google.cloud") or p == "googleapis":
        return "gcp"
    if "google-cloud" in p or "cloud.google.com" in p:
        return "gcp"
    # Java GCP SDK: com.google.cloud.*, com.google.api.*
    if p.startswith("com.google.cloud") or p.startswith("com.google.api"):
        return "gcp"
    if p.startswith("@azure") or p.startswith("azure-") or p.startswith("azure."):
        return "azure"
    if "azure-sdk-for-go" in p:
        return "azure"
    # Java Azure SDK: com.azure.*, com.microsoft.azure.*
    if p.startswith("com.azure") or p.startswith("com.microsoft.azure"):
        return "azure"
    return None


# â”€â”€ Manifest dependency declarations â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _declared_deps_python(service_path):
    """Use tomllib (stdlib in 3.11+) to parse pyproject.toml properly.

    Captures ONLY the `[project].dependencies` list and any
    `[project.optional-dependencies.*]` lists (plus poetry equivalents).
    The previous regex-based parser leaked field names like `name`,
    `version`, `description`, `requires-python` into the deps list.
    """
    deps = []
    ptoml = os.path.join(service_path, "pyproject.toml")
    if os.path.isfile(ptoml):
        try:
            import tomllib
            with open(ptoml, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            data = None
        if isinstance(data, dict):
            # PEP 621 style
            proj = data.get("project") or {}
            if isinstance(proj, dict):
                # `dependencies = ["fastapi", "pydantic"]`
                for entry in (proj.get("dependencies") or []):
                    name = _strip_pep508(entry)
                    if name:
                        deps.append(name)
                # `optional-dependencies = {"dev": [...], "test": [...]}`
                opt = proj.get("optional-dependencies") or {}
                if isinstance(opt, dict):
                    for group_deps in opt.values():
                        for entry in (group_deps or []):
                            name = _strip_pep508(entry)
                            if name:
                                deps.append(name)
            # Poetry style
            poetry = (data.get("tool") or {}).get("poetry") or {}
            if isinstance(poetry, dict):
                for section in ("dependencies", "dev-dependencies"):
                    block = poetry.get(section) or {}
                    if isinstance(block, dict):
                        # Skip "python" entry â€” that's the runtime spec
                        for name in block.keys():
                            if name.lower() != "python":
                                deps.append(name)
    req = os.path.join(service_path, "requirements.txt")
    if os.path.isfile(req):
        try:
            with open(req, encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or s.startswith("-"):
                        continue
                    name = re.split(r"[=<>!\[]", s, 1)[0].strip()
                    if name:
                        deps.append(name)
        except Exception:
            pass
    return list(dict.fromkeys(deps))


def _strip_pep508(entry):
    """Reduce a PEP 508 requirement string to its package name.

    Handles cases like:
        fastapi                       â†’ fastapi
        fastapi==0.100.0              â†’ fastapi
        fastapi[standard]             â†’ fastapi
        fastapi >= 0.100              â†’ fastapi
        fastapi[standard] >= 0.100    â†’ fastapi
        fastapi ; python_version >= "3.10"  â†’ fastapi
    """
    if not isinstance(entry, str):
        return None
    s = entry.strip()
    if not s:
        return None
    # Drop environment marker after ';'
    s = s.split(";", 1)[0]
    # Drop extras [foo]
    s = re.split(r"\[", s, 1)[0]
    # Drop version spec
    s = re.split(r"[=<>!~ ]", s, 1)[0]
    return s.strip() or None


def _declared_deps_node(service_path):
    pkg = os.path.join(service_path, "package.json")
    if not os.path.isfile(pkg):
        return []
    try:
        with open(pkg, encoding="utf-8") as f:
            j = json.load(f)
    except Exception:
        return []
    deps = []
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        if isinstance(j.get(section), dict):
            deps.extend(j[section].keys())
    return list(dict.fromkeys(deps))


def _declared_deps_java(service_path):
    """Parse pom.xml + build.gradle[.kts] for declared deps.

    Returns identifiers in `groupId:artifactId` form for Maven, or whatever
    string appears in the `implementation '...:...:...'` line for Gradle.
    """
    deps = []
    pom = os.path.join(service_path, "pom.xml")
    if os.path.isfile(pom):
        try:
            with open(pom, encoding="utf-8") as f:
                txt = f.read()
            for m in re.finditer(r"<dependency>(.*?)</dependency>", txt, re.DOTALL):
                block = m.group(1)
                ga = re.search(r"<groupId>([^<]+)</groupId>", block)
                ar = re.search(r"<artifactId>([^<]+)</artifactId>", block)
                if ar:
                    name = ar.group(1).strip()
                    if ga:
                        name = "{}:{}".format(ga.group(1).strip(), name)
                    deps.append(name)
        except Exception:
            pass

    for gname in ("build.gradle", "build.gradle.kts"):
        g = os.path.join(service_path, gname)
        if not os.path.isfile(g):
            continue
        try:
            with open(g, encoding="utf-8") as f:
                txt = f.read()
            # Patterns:
            #   implementation 'org.springframework:spring-core:5.3.0'
            #   implementation("org.springframework:spring-core:5.3.0")
            #   api 'group:artifact'
            for m in re.finditer(
                r"(?:implementation|api|compileOnly|runtimeOnly|"
                r"testImplementation|testCompileOnly|testRuntimeOnly|"
                r"annotationProcessor)\s*\(?[\"']([^\"']+)[\"']",
                txt,
            ):
                spec = m.group(1)
                parts = spec.split(":")
                if len(parts) >= 2:
                    deps.append("{}:{}".format(parts[0], parts[1]))
                else:
                    deps.append(spec)
        except Exception:
            pass

    return list(dict.fromkeys(deps))


def _declared_deps_go(service_path):
    gomod = os.path.join(service_path, "go.mod")
    if not os.path.isfile(gomod):
        return []
    deps = []
    try:
        with open(gomod, encoding="utf-8") as f:
            txt = f.read()
        # Handle both single-line `require X v1` and grouped `require (...)` forms.
        in_group = False
        for line in txt.splitlines():
            s = line.strip()
            if s.startswith("require ("):
                in_group = True
                continue
            if in_group and s == ")":
                in_group = False
                continue
            target = s
            if s.startswith("require "):
                target = s[len("require "):].strip()
            if in_group or s.startswith("require "):
                parts = target.split()
                if parts and "/" in parts[0]:
                    deps.append(parts[0])
    except Exception:
        pass
    return list(dict.fromkeys(deps))


def _normalize(name):
    """Crude normalization so we can compare manifest name to imported name."""
    return name.lower().replace("-", "_").replace(".", "_")


# Python stdlib top-level module names — used to filter `os`, `pathlib`,
# `logging` etc. out of "external packages" before they reach the
# synthesizer.  `sys.stdlib_module_names` is Python 3.10+ stdlib.
try:
    _PY_STDLIB = set(sys.stdlib_module_names)  # type: ignore[attr-defined]
except AttributeError:
    _PY_STDLIB = set()  # fallback for very old Python (won't happen in 3.11+ sandbox)

# Node.js built-in modules (CommonJS / ESM core).  Recognized via `node:`
# protocol prefix OR by bare name.
_NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster",
    "console", "constants", "crypto", "dgram", "dns", "domain", "events",
    "fs", "http", "http2", "https", "inspector", "module", "net", "os",
    "path", "perf_hooks", "process", "punycode", "querystring", "readline",
    "repl", "stream", "string_decoder", "sys", "timers", "tls",
    "trace_events", "tty", "url", "util", "v8", "vm", "wasi", "worker_threads",
    "zlib",
}


# Python import-name ↔ pip-name aliases.  When a regex scan finds
# `import jwt`, we want it to collapse onto `PyJWT` (the pip name used in
# manifests) so external_packages doesn't list both forms.  Map import-name
# (lowercase) → canonical pip-name (preserving case).
_PY_IMPORT_TO_PIP = {
    "jwt":         "PyJWT",
    "pil":         "Pillow",
    "bs4":         "beautifulsoup4",
    "multipart":   "python-multipart",
    "yaml":        "PyYAML",
    "skimage":     "scikit-image",
    "sklearn":     "scikit-learn",
    "cv2":         "opencv-python",
    "magic":       "python-magic",
    "dateutil":    "python-dateutil",
    "dotenv":      "python-dotenv",
    "google":      "google-api-python-client",  # ambiguous, but most common
    "mx":          "mx-pylinker",  # rare; keep map small but explicit
}


def _classify_external_import(imp, lang, own_pkg, internal_tops):
    """Classify a single textually-detected import name.

    Returns the canonical external-package name to record, or None if the
    import is internal-relative / stdlib / built-in / our own project
    (and should NOT be recorded as an external dep).
    """
    if not imp:
        return None
    s = imp.strip()
    # Skip our own project package name (auto-detected from SCIP defs)
    if own_pkg and (s == own_pkg or s.split(".")[0] == own_pkg):
        return None
    # SCIP emits `python-stdlib` as a pseudo-package for any stdlib reference
    # — that's an internal artefact of the indexer, not pip-installable.
    if s == "python-stdlib":
        return None

    if lang == "python":
        # `from package.sub.thing import X` → top-level is `package`
        top = s.split(".")[0]
        if not top or top.startswith("_") or len(top) < 2:
            return None
        # Internal: any directory at the service root counts as internal
        if top in internal_tops:
            return None
        # Stdlib: filter out `os`, `pathlib`, `datetime`, `logging`, etc.
        if top in _PY_STDLIB:
            return None
        # Map import-name to canonical pip-name when we know the alias
        # (PyJWT vs jwt, Pillow vs PIL, etc.).
        return _PY_IMPORT_TO_PIP.get(top.lower(), top)

    if lang in ("typescript", "javascript"):
        # Strip the `node:` protocol prefix (built-in indicator)
        if s.startswith("node:"):
            return None
        # TypeScript / Vite / Webpack path alias: `@/X` is conventionally
        # mapped to `./src/X` in tsconfig.json#paths.  Treat as internal.
        if s.startswith("@/"):
            return None
        # Scoped npm package: keep BOTH `@scope` and `/name`
        if s.startswith("@"):
            parts = s.split("/", 2)
            if len(parts) >= 2:
                return "/".join(parts[:2])
            return None  # malformed `@scope` without `/name`
        # Plain package: take first slash-segment
        top = s.split("/", 1)[0]
        if not top:
            return None
        # Node built-in
        if top in _NODE_BUILTINS:
            return None
        # Internal directory at service root
        if top in internal_tops:
            return None
        return top

    if lang == "go":
        # Go imports are full paths like "github.com/x/y/z" or stdlib "fmt"
        if "/" not in s:
            # Stdlib (fmt, os, strings, etc.) — no dots in path either
            return None
        return s

    if lang == "java":
        # Java's `import com.foo.bar.Baz;` → drop trailing class, keep package
        if "." in s:
            top = s.split(".")[0]
            # Filter java stdlib
            if top in ("java", "javax", "jakarta"):
                return None
            return ".".join(s.split(".")[:2]) if "." in s else s
        return s

    return s


# ── Shape-E messaging constants (Pub/sub topic edges) ───────────────────────
#
# Detect string literals that look like topic names AND appear on lines with
# publish/subscribe semantics.  Output: { topic_name: {role, file, line} }
# where role is "pub" (publisher), "sub" (subscriber), or "both".
#
# Host-side correlator pairs publishers and subscribers of the same topic
# across services to derive directed edges.  This is the workhorse signal
# for event-driven architectures (Kafka, RabbitMQ, SNS/SQS, NATS, EventBridge,
# Cloud Pub/Sub).
#
# Recall-vs-precision posture: this is a regex over source text, NOT a SCIP
# symbol resolution.  The host filters by cross-service topic match (publishers
# and subscribers of the SAME topic must both be detected for an edge), which
# is a strong precision filter — a stray topic-like string in one service
# alone produces no edges.

# Topic name shape: lowercase letters/digits with dot/dash/underscore
# separators, at least two segments.  Catches `user.created`, `order_event`,
# `payment.succeeded`, `shipping-update`.  Min 4 chars to avoid noise.
_TOPIC_LITERAL_RE = re.compile(
    r"""['"]([a-z][a-z0-9]*(?:[.\-_][a-z][a-z0-9]*){1,})['"]""",
)

# Publish-side keywords.  Looking for these on the same line as the topic
# literal.  Covers: Kafka producers, RabbitMQ/AMQP, AWS SNS/SQS/EventBridge,
# GCP Pub/Sub, Azure Service Bus, Redis pub/sub, NATS.
_PUB_KW_RE = re.compile(
    r"\b(?:publish|produce|emit|\.send\b|"
    r"send_message|send_messages|put_events|publish_message|"
    r"@?Publisher|KafkaProducer|sns_publish|sqs_send|"
    r"basic_publish|topic\.publish|producer\.send)\b",
    re.IGNORECASE,
)

# Subscribe-side keywords.
_SUB_KW_RE = re.compile(
    r"\b(?:consume|subscribe|on_message|"
    r"@?Consumer|@?Subscriber|@?KafkaListener|@?EventListener|"
    r"KafkaConsumer|RabbitMQConsumer|"
    r"basic_consume|message_handler|receive_message|"
    r"@app\.task|@shared_task|@celery\.task)\b",
    re.IGNORECASE,
)


def _scan_messaging_constants(service_path, lang):
    """Walk source files; extract topic literals on lines with pub/sub kw.

    Returns: {topic_name: {role: 'pub'|'sub'|'both', file, line}}
    First-occurrence file/line are preserved as evidence for the host.
    """
    out = {}

    _EXT_MAP = {
        "python":     (".py",),
        "go":         (".go",),
        "java":       (".java", ".kt"),
        "typescript": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"),
        "javascript": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"),
    }
    exts = _EXT_MAP.get(lang, (".py", ".go", ".java", ".ts", ".js"))

    for dp, dns, fns in os.walk(service_path):
        dns[:] = [d for d in dns
                  if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            if os.path.splitext(fn)[1].lower() not in exts:
                continue
            p = os.path.join(dp, fn)
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(250_000)
            except OSError:
                continue
            rel = os.path.relpath(p, service_path).replace("\\", "/")
            for lineno, line in enumerate(text.split("\n"), start=1):
                if "'" not in line and '"' not in line:
                    continue
                has_pub = bool(_PUB_KW_RE.search(line))
                has_sub = bool(_SUB_KW_RE.search(line))
                if not (has_pub or has_sub):
                    continue
                for m in _TOPIC_LITERAL_RE.finditer(line):
                    topic = m.group(1)
                    role = "pub" if has_pub else "sub"
                    if topic in out:
                        if out[topic]["role"] != role:
                            out[topic]["role"] = "both"
                    else:
                        out[topic] = {
                            "role": role, "file": rel, "line": lineno,
                        }
    return out


def _scan_imports_regex(service_path, lang):
    """Text-level pass over source files to collect imported top-level names.

    Backup signal for dead-dep detection: scip-python and scip-typescript
    only resolve external symbols if the dep is actually installed
    (site-packages / node_modules).  Without that, every external import
    looks unresolved â€” causing real deps to be flagged "dead".  This regex
    pass catches them by import-statement syntax alone.
    """
    imports = set()
    if lang == "python":
        py_pat = re.compile(
            r"^\s*(?:from\s+([a-zA-Z_][a-zA-Z0-9_]*)|import\s+([a-zA-Z_][a-zA-Z0-9_]*))",
            re.MULTILINE,
        )
        exts = (".py",)
    elif lang in ("typescript", "javascript"):
        # `import X from 'pkg'`, `import {X} from 'pkg'`, `import 'pkg'`,
        # `require('pkg')`, `import('pkg')` â€” all single-quoted or double.
        js_pat = re.compile(
            r"""(?:from\s*|require\s*\(\s*|import\s*\(\s*|import\s+)['"]([^'"]+)['"]""",
        )
        exts = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
    elif lang == "go":
        # `import "github.com/x/y"` or `import ( "a" \n "b" )` blocks.
        go_pat = re.compile(r'"([a-zA-Z][a-zA-Z0-9_./\-]+)"')
        exts = (".go",)
    elif lang == "java":
        java_pat = re.compile(
            r"^\s*import\s+(?:static\s+)?([a-zA-Z_][a-zA-Z0-9_.]+)",
            re.MULTILINE,
        )
        exts = (".java",)
    else:
        return imports

    for dp, dns, fns in os.walk(service_path):
        dns[:] = [d for d in dns
                  if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in exts:
                continue
            p = os.path.join(dp, fn)
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(250_000)  # size-cap matches AST extractor
            except OSError:
                continue
            if lang == "python":
                for m in py_pat.finditer(text):
                    imports.add(m.group(1) or m.group(2))
            elif lang in ("typescript", "javascript"):
                for m in js_pat.finditer(text):
                    spec = m.group(1)
                    if spec.startswith(".") or spec.startswith("/"):
                        continue  # relative import â†’ internal
                    # Take scoped package (@scope/name) or first segment
                    if spec.startswith("@"):
                        parts = spec.split("/", 2)
                        imports.add("/".join(parts[:2]))
                    else:
                        imports.add(spec.split("/", 1)[0])
            elif lang == "go":
                for m in go_pat.finditer(text):
                    path = m.group(1)
                    # Only treat as external if it has a dot in first segment
                    # (e.g. github.com/...) â€” stdlib packages have no dot.
                    imports.add(path)
            elif lang == "java":
                for m in java_pat.finditer(text):
                    imports.add(m.group(1))
    return imports


# Packages declared in manifests but loaded *dynamically* at runtime by
# other libraries â€” common false positives for static dead-dep analysis.
# Keep this list short and well-justified; over-listing hides real dead deps.
_PY_RUNTIME_TRANSITIVE = {
    # FastAPI: form/file uploads
    "python-multipart",
    # pydantic: EmailStr / dnspython lookups
    "email-validator",
    # Lazy-loaded TestClient backend (only if tests run in the container)
    "httpx",
    # SQLAlchemy/SQLModel drivers â€” loaded via connection-URL dialect
    "psycopg", "psycopg2", "psycopg2-binary", "asyncpg",
    "pymysql", "mysqlclient", "mysql-connector-python",
    "cx-oracle", "cx_oracle",
    # ASGI/WSGI servers â€” invoked from Dockerfile CMD, never imported
    "gunicorn", "uvicorn", "hypercorn", "daphne", "waitress",
    # Build/runtime tools
    "setuptools", "pip", "wheel", "typing-extensions",
}
_NODE_RUNTIME_TRANSITIVE = {
    # Build-time-only tools â€” Vite/Webpack pick them up via config
    "@biomejs/biome", "@vitejs/plugin-react-swc", "@vitejs/plugin-react",
    "@tailwindcss/vite", "vite", "tailwindcss", "tw-animate-css",
    # Type declarations â€” auto-loaded by tsconfig, never imported
    # (matched as @types/* prefix below, not by exact name)
    # Test runners â€” invoked via CLI, not imported as modules
    "@playwright/test",
    # Codegen tools
    "@hey-api/openapi-ts",
    # Devtools (only used in dev mode, often unimported)
    "@tanstack/router-devtools",
}


def _dead_deps(service_path, lang, used_packages):
    """Compute manifest deps that have no reference in code.

    Combines two sources of "used" signal:
      1. SCIP-resolved external_refs (only present when the dep was
         installed in site-packages / node_modules during indexing).
      2. Regex scan of import statements in source (catches deps that
         SCIP couldn't resolve due to missing installations).
    """
    if lang == "python":
        declared = _declared_deps_python(service_path)
    elif lang == "typescript":
        declared = _declared_deps_node(service_path)
    elif lang == "go":
        declared = _declared_deps_go(service_path)
    elif lang == "java":
        declared = _declared_deps_java(service_path)
    else:
        return []
    used_norm = set()
    # SCIP-resolved external refs
    for u in used_packages:
        if u:
            used_norm.add(_normalize(u))
            used_norm.add(_normalize(u.split("/")[0]))
            used_norm.add(_normalize(u.split("/")[-1]))
            for sep in (" ", "/", "."):
                for part in u.split(sep):
                    if part:
                        used_norm.add(_normalize(part))
    # Regex-scanned imports (the backup signal that catches uninstalled deps)
    for u in _scan_imports_regex(service_path, lang):
        if u:
            used_norm.add(_normalize(u))
            # For dotted imports like "fastapi.routing", also add "fastapi"
            if "." in u:
                used_norm.add(_normalize(u.split(".")[0]))
            # For Go paths, also add path segments
            if "/" in u:
                for seg in u.split("/"):
                    used_norm.add(_normalize(seg))
    dead = []
    for d in declared:
        # Java deps are "group:artifact" â€” check both halves separately
        # because scip-java's symbols may only mention one side.
        candidates = [d]
        if ":" in d:
            g, a = d.split(":", 1)
            candidates.extend([g, a])
            candidates.extend([s for s in g.split(".") if s])
        # Python pip-name to import-name variants:
        #   python-multipart â†’ multipart, pyjwt â†’ jwt, etc.
        if lang == "python":
            for c in list(candidates):
                n = _normalize(c)
                if n.startswith("python_") and len(n) > 7:
                    candidates.append(n[7:])
                if n.startswith("py") and len(n) > 2 and not n.startswith("py_"):
                    candidates.append(n[2:])
        hit = any(_normalize(c) in used_norm for c in candidates)
        if hit:
            continue
        # Known-transitive whitelist: these are declared deliberately but
        # loaded by other libraries dynamically (never directly imported),
        # so static analysis can't see them.  Marking them dead would lead
        # to broken Dockerfiles.
        d_low = d.lower()
        if lang == "python" and d_low in _PY_RUNTIME_TRANSITIVE:
            continue
        if lang in ("typescript", "javascript"):
            if d_low in _NODE_RUNTIME_TRANSITIVE:
                continue
            if d_low.startswith("@types/"):  # all type-only deps
                continue
        # Java equivalents: build/test/lifecycle plugins, BOM-only deps,
        # things loaded reflectively by Spring.
        if any(s in d_low for s in (
            ":spring-boot-starter-test",
            ":junit", ":mockito",
            "-bom", ":lombok",
        )):
            continue
        dead.append(d)
    return dead


def _entry_modules(import_graph):
    """A module is an entry if nobody else imports it in the internal graph."""
    has_inbound = set()
    for src, dsts in import_graph.items():
        for d in dsts:
            has_inbound.add(d)
    return sorted(f for f in import_graph if f not in has_inbound)


def _pick_primary_entry(entry_modules, lang):
    """From a list of entry candidates, pick the single most-likely runtime
    entry point â€” the one a Dockerfile CMD would invoke.

    Heuristics applied in order of priority:
      1. File matches a canonical entry name (main.py, server.js, app.py,
         index.ts, etc.) AND is at the shallowest depth.
      2. File contains conventional service-entry path tokens
         (app/main, src/main, cmd/*/main, etc.).
      3. Shortest path wins as a final tie-breaker.

    Files in obvious non-runtime locations (tests/, alembic/versions/,
    migrations/, scripts/, __init__.py) are de-prioritised.
    """
    if not entry_modules:
        return None

    canonical_names = {
        "python":     {"main.py", "app.py", "__main__.py", "server.py", "run.py", "wsgi.py", "asgi.py"},
        "typescript": {"main.ts", "main.tsx", "index.ts", "index.tsx",
                       "server.ts", "app.ts", "main.js", "index.js", "server.js", "app.js"},
        "javascript": {"index.js", "main.js", "server.js", "app.js"},
        "go":         {"main.go"},
        "java":       set(),  # Java entry is determined by `public static void main` location
    }
    canon = canonical_names.get(lang, set())

    def _score(path):
        basename = path.rsplit("/", 1)[-1]
        depth = path.count("/")
        # Penalties
        is_test = any(seg in path.lower() for seg in (
            "test/", "tests/", "/test_", "__test__"))
        is_migration = any(seg in path for seg in (
            "alembic/versions/", "migrations/", "/migrate/"))
        is_init = basename == "__init__.py"
        is_script = any(seg in path for seg in ("/scripts/", "_pre_start.py"))
        is_config = any(seg in basename for seg in (
            ".config.ts", ".config.js", ".config.py", "settings.py"))
        is_d_ts = basename.endswith(".d.ts")
        is_gen = ".gen." in basename or basename.endswith(".gen.ts")
        # Lower score = more preferred.  Negative score for canonical names.
        score = depth * 10  # Prefer shallower paths
        if basename in canon:
            score -= 1000  # Strong preference for canonical names
        if is_test:        score += 5000
        if is_migration:   score += 5000
        if is_init:        score += 2000
        if is_script:      score += 1000
        if is_config:      score += 500
        if is_d_ts:        score += 3000
        if is_gen:         score += 3000
        return score

    return sorted(entry_modules, key=_score)[0]


def _analyze(service_path, exclude_subdirs=None):
    out = {
        "service_path": service_path,
        "language": None,
        "indexer_ok": False,
        "error": None,
        "duration_ms": 0,
        "files_indexed": 0,
        "import_graph": {},
        "external_refs": {},
        "call_graph": {},
        "cloud_sdk_call_sites": [],
        "entry_modules": [],
        "dead_deps": [],
        "excluded_subdirs": list(exclude_subdirs or []),
    }

    if not _SCIP_OK:
        out["error"] = "scip_pb2 not importable: " + (_SCIP_IMPORT_ERR or "?")
        return out

    lang_debug = {}
    lang = _detect_lang(service_path, exclude_subdirs=exclude_subdirs,
                        debug=lang_debug)
    out["language"]      = lang
    out["lang_counts"]   = lang_debug.get("lang_counts", {})
    out["sample_files"]  = lang_debug.get("sample_files", {})
    out["top_dirs"]      = lang_debug.get("top_dirs", [])
    if lang is None:
        out["error"] = "no recognized source files"
        return out

    # Install language deps so scip-* can resolve external symbols.
    # Without this, external_packages is empty and own_package detection
    # fails on every service — cascading into zero edges downstream.
    dep_env, dep_ms, dep_summary = _install_deps(lang, service_path)
    out["dep_install_duration_ms"] = dep_ms
    out["dep_install_summary"] = dep_summary

    scip_path, err, ms = _run_indexer(lang, service_path, extra_env=dep_env)
    out["duration_ms"] = ms
    if scip_path is None:
        out["error"] = err
        return out
    out["indexer_ok"] = True

    try:
        facts = _parse_scip(scip_path)
    except Exception as e:
        out["error"] = "parse: {}: {}".format(type(e).__name__, str(e)[:200])
        return out

    # Augment SCIP-resolved external refs with regex-scanned imports.
    # Reason: scip-python and scip-typescript only resolve symbols to their
    # actual packages when the deps are pip/npm-installed in the sandbox.
    # Without that, e.g. `from fastapi import FastAPI` produces a symbol
    # SCIP can't trace back to the `fastapi` package â€” so `fastapi`
    # disappears from external_refs even though it's heavily used.
    # The regex scanner catches all textually-declared imports as a
    # backstop, regardless of installation state.
    regex_imports = _scan_imports_regex(service_path, lang)
    # Compute project-internal top-level dirs so we can filter out internal
    # imports like `from app.X import ...` (where `app` is a subdir of the
    # service, not a pip package).
    internal_tops = set()
    try:
        for entry in os.listdir(service_path):
            full_p = os.path.join(service_path, entry)
            if (os.path.isdir(full_p) and entry not in SKIP_DIRS
                    and not entry.startswith(".")):
                internal_tops.add(entry)
    except OSError:
        pass

    augmented = dict(facts["external_refs"])
    own_pkg = facts.get("own_package")
    seen_ext = set()
    for imp in regex_imports:
        normalized = _classify_external_import(
            imp, lang, own_pkg, internal_tops,
        )
        if normalized is not None:
            seen_ext.add(normalized)
    if seen_ext:
        augmented["__regex__"] = sorted(seen_ext)

    out["files_indexed"]         = facts["files_indexed"]
    out["import_graph"]          = facts["import_graph"]
    out["external_refs"]         = augmented
    out["call_graph"]            = facts["call_graph"]
    out["cloud_sdk_call_sites"]  = facts["cloud_sdk_call_sites"]
    _ems = _entry_modules(facts["import_graph"])
    out["files_indexed"]         = facts["files_indexed"]
    # Heavy graph dicts are summarized to counts here rather than transmitted
    # whole — sending the full import_graph / call_graph / per-file
    # external_refs adds ~40 KB to stdout, which over ACI's WS can drop a
    # byte or two and bit-shift the base64 decode at the host side
    # (observed: JSON parse fails ~42 KB into the decoded payload).
    out["import_edge_count"]     = sum(len(v) for v in facts["import_graph"].values())
    out["call_graph_edge_count"] = sum(len(v) for v in facts["call_graph"].values())
    out["cloud_sdk_call_sites"]  = facts["cloud_sdk_call_sites"]
    # Shape-A: filtered RPC-client references for cross-service edge derivation.
    # Compact even on the chattiest service: { ClassName: {file, line, package} }.
    out["rpc_client_refs"]       = facts.get("rpc_client_refs") or {}
    # Shape-B/D: package → [class_names] for ALL class-like external refs.
    # Host correlates package against {service.own_package} to derive edges.
    out["foreign_class_refs"]    = facts.get("foreign_class_refs") or {}
    # Shape-E: topic literals appearing on publish/subscribe-context lines.
    # { topic: {role, file, line} }.  Host correlates publishers ↔ subscribers
    # of the same topic across services.  Cheap (regex over source files we
    # already walk for _scan_imports_regex); precision is enforced host-side
    # by requiring the same topic to appear on BOTH ends.
    try:
        out["topic_constants"]   = _scan_messaging_constants(service_path, lang)
    except Exception:
        out["topic_constants"]   = {}
    out["entry_modules"]         = _ems
    out["primary_entry_module"]  = _pick_primary_entry(_ems, lang)
    out["role_stats"]            = facts.get("role_stats", {})
    out["kind_stats"]            = facts.get("kind_stats", {})
    out["own_package"]           = facts.get("own_package")

    # Aggregate external_refs from all sources (SCIP per-file + regex scan)
    # into a single flat sorted list, deduplicating dash/underscore variants
    # (e.g. `pydantic-settings` vs `pydantic_settings` are the same package).
    used = set()
    seen_canonical = {}  # canonical_form → first-seen original spelling
    for refs in augmented.values():
        for r in refs:
            if not r:
                continue
            used.add(r)
            # Canonicalize for output dedup: lowercase + dashes-to-underscores,
            # BUT keep the original spelling that came first (preserves the
            # form used in manifests, which the dead-dep matcher expects).
            canon = r.lower().replace("-", "_")
            seen_canonical.setdefault(canon, r)
    out["external_packages"]     = sorted(seen_canonical.values())
    out["regex_imports_count"]   = len(regex_imports)
    out["dead_deps"]             = _dead_deps(service_path, lang, used)

    # Free the .scip file (can be many MB on large repos).
    try:
        os.remove(scip_path)
    except OSError:
        pass

    return out


def main():
    if len(sys.argv) < 2:
        service_paths = []
    else:
        try:
            service_paths = json.loads(base64.b64decode(sys.argv[1]).decode())
        except Exception:
            service_paths = []

    out = {
        "scip_available":   _SCIP_OK,
        "scip_import_error": _SCIP_IMPORT_ERR,
        "services":         {},
    }
    # When one service path is a parent of another (e.g. "." contains
    # "frontend"), the parent's walker must exclude the child to avoid
    # double-counting files for language detection.
    normalized = [(sp, "" if sp in ("", ".") else sp.strip("/")) for sp in service_paths]
    for sp, sp_norm in normalized:
        key = sp or "."
        full = REPO_ROOT if sp in ("", ".") else os.path.join(REPO_ROOT, sp_norm)
        if not os.path.isdir(full):
            out["services"][key] = {"error": "not a directory: " + full}
            continue

        # Compute exclusions: any other service whose path lies inside ours.
        # We only care about immediate child names for the os.walk filter.
        exclusions = []
        for other, other_norm in normalized:
            if not other_norm or other_norm == sp_norm:
                continue
            if sp_norm == "":  # we're scanning root â†’ every other path is a child
                exclusions.append(other_norm.split("/")[0])
            elif other_norm.startswith(sp_norm + "/"):
                rel = other_norm[len(sp_norm) + 1:]
                exclusions.append(rel.split("/")[0])

        out["services"][key] = _analyze(full, exclude_subdirs=exclusions)

    # Emit result framed in `||GZ:...||` on stdout.  Pipeline:
    #   json.dumps  → ~58 KB
    #   gzip        → ~5 KB  (JSON has huge redundancy)
    #   base64      → ~7 KB
    #   stdout with 160-char line splits + ||GZ:...|| framing
    # The gzip layer is critical: previous plain-base64 transport occasionally
    # dropped 1-2 base64 chars over the WS for payloads >40 KB, bit-shifting
    # the rest into garbage with no way to detect.  Gzip's CRC + magic-bytes
    # check means corruption now produces a hard decode error at the host
    # instead of silent garbage.
    raw_json = json.dumps(out, ensure_ascii=False).encode()
    payload = base64.b64encode(gzip.compress(raw_json, compresslevel=6)).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i+160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")


try:
    main()
except Exception:
    # Crash recovery: emit a framed diagnostic JSON to stdout so the host
    # always sees the traceback rather than an empty/corrupted stream.
    tb = traceback.format_exc()
    err_doc = {
        "scip_available":   _SCIP_OK,
        "scip_import_error": _SCIP_IMPORT_ERR,
        "services":         {},
        "fatal_error":      tb[:4000],
    }
    try:
        raw_json = json.dumps(err_doc, ensure_ascii=False).encode()
        payload = base64.b64encode(gzip.compress(raw_json, compresslevel=6)).decode()
        sys.stdout.write("||GZ:")
        for i in range(0, len(payload), 160):
            sys.stdout.write(payload[i:i+160])
            sys.stdout.write("\n")
        sys.stdout.write("||\n")
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
