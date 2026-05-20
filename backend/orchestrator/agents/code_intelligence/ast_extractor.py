"""Sandbox-side AST extraction script.

Executed inside the ACI sandbox via base64-encoded `python3 -c` write +
`python3 /tmp/ast_extract.py <b64_service_paths>`.  Uses tree-sitter-languages
(auto-installed on first run) to parse source files under each service path
and emit structural facts (env vars with required/optional classification,
port literals, entry points, framework instantiations, cloud SDK references).

The script writes a single base64-encoded JSON document to stdout, chunked at
160 chars/line and framed with `||` markers — same convention as
`_run_kompose` so PTY artefacts can be stripped on the host side.

V1 supports Python.  Add more languages by defining `_extract_<lang>` and
registering it in `EXTRACTORS` inside the embedded script.
"""

AST_EXTRACTOR_SCRIPT = r'''
import os, sys, json, base64, traceback

# tree-sitter + tree-sitter-languages are pre-installed in the sandbox image
# (see Dockerfile.sandbox, pinned versions: tree-sitter==0.21.3,
# tree-sitter-languages==1.10.2 — newer tree-sitter breaks the languages pkg).
try:
    from tree_sitter_languages import get_parser
    _TS_OK = True
    _TS_IMPORT_ERR = None
except Exception as _e:
    _TS_OK = False
    _TS_IMPORT_ERR = "{}: {}".format(type(_e).__name__, str(_e)[:200])

REPO_ROOT = "/repo"
MAX_FILES_PER_SERVICE = 250
MAX_FILE_BYTES = 250_000

EXT_LANG = {
    ".py":   "python",
    ".js":   "javascript",
    ".mjs":  "javascript",
    ".cjs":  "javascript",
    ".jsx":  "javascript",
    ".ts":   "typescript",
    ".tsx":  "tsx",
    ".go":   "go",
    ".java": "java",
}

SKIP_DIRS = {
    "node_modules", "vendor", ".venv", "venv", ".git",
    "__pycache__", "target", "dist", "build", ".tox",
    ".next", ".nuxt", "site-packages", "out", "bin", "obj",
}

def _iter_files(root):
    count = 0
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in EXT_LANG:
                continue
            p = os.path.join(dp, fn)
            try:
                if os.path.getsize(p) > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield p, ext
            count += 1
            if count >= MAX_FILES_PER_SERVICE:
                return

def _text(node, src):
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

def _line(node):
    return node.start_point[0] + 1

def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))

def _string_value(node, src):
    if node is None or node.type != "string":
        return None
    s = _text(node, src)
    # Strip Python string-literal prefixes (b, r, u, f, combinations)
    i = 0
    while i < len(s) and s[i] in "bruBRUfF":
        i += 1
    s = s[i:]
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s

# ── Python extractor ──────────────────────────────────────────────────────
_PY_FRAMEWORKS = {
    "Flask":      "Flask",
    "FastAPI":    "FastAPI",
    "Quart":      "Quart",
    "Sanic":      "Sanic",
    "Starlette":  "Starlette",
    "Bottle":     "Bottle",
    "Tornado":    "Tornado",
    "Falcon":     "Falcon",
}
_PY_CLOUD_SDKS = [
    ("boto3",        "aws"),
    ("botocore",     "aws"),
    ("aioboto3",     "aws"),
    ("google.cloud", "gcp"),
    ("google.auth",  "gcp"),
    ("azure.",       "azure"),
]

def _extract_py(tree, src, rel, facts):
    for n in _walk(tree.root_node):
        t = n.type

        # if __name__ == "__main__":
        if t == "if_statement":
            cond = n.child_by_field_name("condition")
            if cond is not None and cond.type == "comparison_operator":
                txt = _text(cond, src)
                if "__name__" in txt and "__main__" in txt:
                    facts["entry_points"].append({
                        "file": rel, "line": _line(n), "kind": "main_guard",
                    })

        # Imports — cloud SDK + framework hints
        if t in ("import_statement", "import_from_statement"):
            txt = _text(n, src)
            for needle, provider in _PY_CLOUD_SDKS:
                if needle in txt:
                    facts["cloud_sdk_calls"].append({
                        "provider": provider, "evidence": txt.strip()[:120],
                        "file": rel, "line": _line(n),
                    })
                    break

        # Function/attribute calls
        if t == "call":
            fn = n.child_by_field_name("function")
            args = n.child_by_field_name("arguments")
            if fn is None:
                continue
            fn_txt = _text(fn, src)

            # os.getenv("X") / os.getenv("X", "default")
            # os.environ.get("X") / os.environ.get("X", "default")
            if fn_txt in ("os.getenv", "os.environ.get"):
                str_args = []
                arg_count = 0
                if args is not None:
                    for c in args.children:
                        if c.type in (",", "(", ")"):
                            continue
                        arg_count += 1
                        if c.type == "string":
                            str_args.append((arg_count, _string_value(c, src)))
                        else:
                            str_args.append((arg_count, None))
                name = None
                for idx, val in str_args:
                    if idx == 1:
                        name = val
                        break
                if not name:
                    continue
                if arg_count >= 2:
                    default = ""
                    for idx, val in str_args:
                        if idx == 2 and val is not None:
                            default = val
                            break
                    facts["env_vars"]["optional"].append({
                        "name": name, "default": default,
                        "file": rel, "line": _line(n),
                    })
                else:
                    facts["env_vars"]["required"].append({
                        "name": name, "file": rel, "line": _line(n),
                    })
                continue

            # Framework instantiation: Flask(__name__), FastAPI(), etc.
            short = fn_txt.split(".")[-1]
            if short in _PY_FRAMEWORKS:
                facts["frameworks"].append({
                    "name": _PY_FRAMEWORKS[short],
                    "file": rel, "line": _line(n),
                })

            # Port literals near .run(...) and uvicorn.run(...)
            if fn_txt.endswith(".run") or fn_txt in ("uvicorn.run", "hypercorn.run", "serve"):
                if args is not None:
                    for c in args.children:
                        if c.type == "keyword_argument":
                            knm = c.child_by_field_name("name")
                            kvl = c.child_by_field_name("value")
                            if knm is None or kvl is None:
                                continue
                            if _text(knm, src) == "port":
                                vt = _text(kvl, src).strip()
                                if vt.isdigit():
                                    facts["ports"].append({
                                        "value": int(vt), "file": rel,
                                        "line": _line(n), "source": "literal",
                                    })

        # os.environ["X"]  → required env var
        if t == "subscript":
            v = n.child_by_field_name("value")
            sub = n.child_by_field_name("subscript")
            if v is not None and sub is not None and _text(v, src) == "os.environ":
                if sub.type == "string":
                    name = _string_value(sub, src)
                    if name:
                        facts["env_vars"]["required"].append({
                            "name": name, "file": rel, "line": _line(n),
                        })

        # pydantic-settings: class Settings(BaseSettings): FIELD: type [= default]
        # Each field is an env var (required if no default, optional otherwise).
        if t == "class_definition":
            sc = n.child_by_field_name("superclasses")
            if sc is None:
                continue
            sc_txt = _text(sc, src)
            if "BaseSettings" not in sc_txt:
                continue
            body = n.child_by_field_name("body")
            if body is None:
                continue
            for stmt in body.children:
                if stmt.type != "expression_statement":
                    continue
                for child in stmt.children:
                    if child.type != "assignment":
                        continue
                    left = child.child_by_field_name("left")
                    type_ann = child.child_by_field_name("type")
                    right = child.child_by_field_name("right")
                    # Must be annotated (it's a Pydantic field declaration)
                    if left is None or type_ann is None or left.type != "identifier":
                        continue
                    name = _text(left, src)
                    if not name or name.startswith("_"):
                        continue
                    if right is not None:
                        facts["env_vars"]["optional"].append({
                            "name": name,
                            "default": _text(right, src).strip()[:80],
                            "file": rel, "line": _line(stmt),
                        })
                    else:
                        facts["env_vars"]["required"].append({
                            "name": name, "file": rel, "line": _line(stmt),
                        })

# ── JavaScript / TypeScript extractor ─────────────────────────────────────
_JS_FRAMEWORKS = {
    "express":     "Express",
    "Express":     "Express",
    "fastify":     "Fastify",
    "Fastify":     "Fastify",
    "Koa":         "Koa",
    "koa":         "Koa",
    "Hapi":        "Hapi",
    "NestFactory": "NestJS",
    "next":        "Next.js",
}
_JS_CLOUD_SDKS = [
    ("aws-sdk",        "aws"),
    ("@aws-sdk/",      "aws"),
    ("@google-cloud/", "gcp"),
    ("googleapis",     "gcp"),
    ("@azure/",        "azure"),
]

def _extract_js(tree, src, rel, facts):
    for n in _walk(tree.root_node):
        t = n.type

        # ES module imports: import x from 'pkg'
        if t == "import_statement":
            src_node = n.child_by_field_name("source")
            if src_node is not None:
                imp = _text(src_node, src).strip("'\"`")
                for needle, provider in _JS_CLOUD_SDKS:
                    if needle in imp:
                        facts["cloud_sdk_calls"].append({
                            "provider": provider,
                            "evidence": _text(n, src).strip()[:120],
                            "file": rel, "line": _line(n),
                        })
                        break

        # process.env.VAR — required (or optional if used with ||/??)
        if t == "member_expression":
            txt = _text(n, src)
            if txt.startswith("process.env."):
                tail = txt[len("process.env."):]
                # Stop at first non-identifier char
                name = ""
                for ch in tail:
                    if ch.isalnum() or ch == "_":
                        name += ch
                    else:
                        break
                if not name:
                    continue
                # Check parent for `process.env.X || "default"` or `?? "default"`
                parent = n.parent
                has_default = False
                default_val = ""
                if parent is not None and parent.type == "binary_expression":
                    op = parent.child_by_field_name("operator")
                    right = parent.child_by_field_name("right")
                    if op is not None and right is not None:
                        if _text(op, src) in ("||", "??"):
                            rt = _text(right, src).strip()
                            has_default = True
                            default_val = rt.strip("'\"`")[:80]
                if has_default:
                    facts["env_vars"]["optional"].append({
                        "name": name, "default": default_val,
                        "file": rel, "line": _line(n),
                    })
                else:
                    facts["env_vars"]["required"].append({
                        "name": name, "file": rel, "line": _line(n),
                    })

        # Function/method calls: framework factories, .listen(PORT), require()
        if t == "call_expression":
            fn = n.child_by_field_name("function")
            args = n.child_by_field_name("arguments")
            if fn is None:
                continue
            fn_txt = _text(fn, src)

            # CommonJS require('pkg')
            if fn_txt == "require" and args is not None:
                for c in args.children:
                    if c.type == "string":
                        mod = _text(c, src).strip("'\"`")
                        for needle, provider in _JS_CLOUD_SDKS:
                            if needle in mod:
                                facts["cloud_sdk_calls"].append({
                                    "provider": provider,
                                    "evidence": _text(n, src).strip()[:120],
                                    "file": rel, "line": _line(n),
                                })
                                break
                        break

            # Framework factory call: express(), fastify(), Koa()...
            short = fn_txt.split(".")[-1]
            if short in _JS_FRAMEWORKS:
                facts["frameworks"].append({
                    "name": _JS_FRAMEWORKS[short],
                    "file": rel, "line": _line(n),
                })

            # .listen(PORT, ...) — port literal detection
            if fn_txt.endswith(".listen") or fn_txt == "listen":
                if args is not None:
                    for c in args.children:
                        if c.type == "number":
                            try:
                                facts["ports"].append({
                                    "value": int(_text(c, src)),
                                    "file": rel, "line": _line(n),
                                    "source": "literal",
                                })
                            except ValueError:
                                pass
                            break

        # new Hapi.Server() / new Koa()
        if t == "new_expression":
            ctor = n.child_by_field_name("constructor")
            if ctor is not None:
                short = _text(ctor, src).split(".")[-1]
                if short in _JS_FRAMEWORKS:
                    facts["frameworks"].append({
                        "name": _JS_FRAMEWORKS[short],
                        "file": rel, "line": _line(n),
                    })

# ── Go extractor ──────────────────────────────────────────────────────────
_GO_FRAMEWORKS = {
    "gin.Default":   "Gin",
    "gin.New":       "Gin",
    "echo.New":      "Echo",
    "fiber.New":     "Fiber",
    "chi.NewRouter": "Chi",
    "mux.NewRouter": "Gorilla Mux",
    "iris.New":      "Iris",
}
_GO_CLOUD_SDKS = [
    ("github.com/aws/aws-sdk-go",          "aws"),
    ("github.com/aws/aws-sdk-go-v2",       "aws"),
    ("cloud.google.com/go",                "gcp"),
    ("github.com/Azure/azure-sdk-for-go",  "azure"),
]

def _extract_go(tree, src, rel, facts):
    is_main_pkg = False
    main_func_line = None
    for n in _walk(tree.root_node):
        t = n.type

        if t == "package_clause":
            if "package main" in _text(n, src):
                is_main_pkg = True

        if t == "function_declaration":
            name = n.child_by_field_name("name")
            if name is not None and _text(name, src) == "main":
                main_func_line = _line(n)

        # Imports: `import "github.com/aws/aws-sdk-go/..."` (single or grouped)
        if t == "import_spec":
            path_node = n.child_by_field_name("path")
            if path_node is not None:
                imp = _text(path_node, src).strip('"`')
                for needle, provider in _GO_CLOUD_SDKS:
                    if needle in imp:
                        facts["cloud_sdk_calls"].append({
                            "provider": provider, "evidence": imp[:120],
                            "file": rel, "line": _line(n),
                        })
                        break

        if t == "call_expression":
            fn = n.child_by_field_name("function")
            args = n.child_by_field_name("arguments")
            if fn is None:
                continue
            fn_txt = _text(fn, src)

            # os.Getenv("X") — Go returns "" on missing, no syntactic
            # distinction between required/optional, so we mark all as required.
            if fn_txt == "os.Getenv" and args is not None:
                for c in args.children:
                    if c.type == "interpreted_string_literal":
                        name = _text(c, src).strip('"`')
                        if name:
                            facts["env_vars"]["required"].append({
                                "name": name, "file": rel, "line": _line(n),
                            })
                        break

            # Framework factory: gin.Default(), echo.New(), etc.
            if fn_txt in _GO_FRAMEWORKS:
                facts["frameworks"].append({
                    "name": _GO_FRAMEWORKS[fn_txt],
                    "file": rel, "line": _line(n),
                })

            # http.ListenAndServe(":8080", h) / fiber/echo/gin .Listen(":3000")
            wants_port = (
                fn_txt in ("http.ListenAndServe", "http.ListenAndServeTLS")
                or fn_txt.endswith(".Listen")
                or fn_txt.endswith(".Run")
                or fn_txt.endswith(".Start")
            )
            if wants_port and args is not None:
                for c in args.children:
                    if c.type == "interpreted_string_literal":
                        addr = _text(c, src).strip('"`')
                        if ":" in addr:
                            tail = addr.rsplit(":", 1)[1]
                            if tail.isdigit():
                                facts["ports"].append({
                                    "value": int(tail), "file": rel,
                                    "line": _line(n), "source": "literal",
                                })
                        break

    if is_main_pkg and main_func_line is not None:
        facts["entry_points"].append({
            "file": rel, "line": main_func_line, "kind": "main_func",
        })

# ── Java extractor ────────────────────────────────────────────────────────
# Note on Java env vars:
#   * `System.getenv("X")` has no two-arg form → marked required.
#   * `@Value("${X}")` → required; `@Value("${X:default}")` → optional.
#   * Spring's `@ConfigurationProperties` classes are not handled yet (they
#     bind to property prefixes rather than to env-named fields directly).
_JAVA_FRAMEWORK_IMPORTS = {
    "org.springframework.boot": "Spring Boot",
    "org.springframework":      "Spring",
    "io.micronaut":             "Micronaut",
    "io.quarkus":               "Quarkus",
    "io.vertx":                 "Vert.x",
    "io.dropwizard":            "Dropwizard",
    "play.api":                 "Play",
    "javax.ws.rs":              "JAX-RS",
    "jakarta.ws.rs":            "JAX-RS",
}
_JAVA_FRAMEWORK_ANNOTATIONS = {
    "SpringBootApplication": "Spring Boot",
    "MicronautApplication":  "Micronaut",
    "QuarkusMain":           "Quarkus",
    "ApplicationPath":       "JAX-RS",
}
_JAVA_CLOUD_SDKS = [
    ("software.amazon.awssdk", "aws"),   # AWS SDK v2
    ("com.amazonaws",          "aws"),   # AWS SDK v1
    ("com.google.cloud",       "gcp"),
    ("com.google.api",         "gcp"),
    ("com.azure",              "azure"),
    ("com.microsoft.azure",    "azure"),
]

def _parse_value_placeholder(s):
    """Parse a Spring `@Value` placeholder string → (name, default_or_None).

    Patterns:
      "${SERVER_PORT}"          → ("SERVER_PORT", None)
      "${SERVER_PORT:8080}"     → ("SERVER_PORT", "8080")
      "Static literal"          → (None, None)
    """
    s = s.strip()
    if not (s.startswith("${") and s.endswith("}")):
        return (None, None)
    inner = s[2:-1]
    if ":" in inner:
        name, default = inner.split(":", 1)
        return (name.strip(), default.strip())
    return (inner.strip(), None)

def _java_modifiers_text(method_node, src):
    """Return concatenated modifier tokens for a Java method_declaration."""
    for c in method_node.children:
        if c.type == "modifiers":
            return _text(c, src)
    return ""

def _extract_java(tree, src, rel, facts):
    for n in _walk(tree.root_node):
        t = n.type

        # Imports → frameworks + cloud SDKs
        if t == "import_declaration":
            txt = _text(n, src)
            for needle, provider in _JAVA_CLOUD_SDKS:
                if needle in txt:
                    facts["cloud_sdk_calls"].append({
                        "provider": provider, "evidence": txt.strip()[:120],
                        "file": rel, "line": _line(n),
                    })
                    break
            for needle, fwname in _JAVA_FRAMEWORK_IMPORTS.items():
                if needle in txt:
                    facts["frameworks"].append({
                        "name": fwname, "file": rel, "line": _line(n),
                    })
                    break

        # `public static void main(String[] args)` → entry point
        if t == "method_declaration":
            name = n.child_by_field_name("name")
            if name is not None and _text(name, src) == "main":
                mtxt = _java_modifiers_text(n, src)
                if "static" in mtxt and "public" in mtxt:
                    facts["entry_points"].append({
                        "file": rel, "line": _line(n), "kind": "main_method",
                    })

        # @SpringBootApplication / @QuarkusMain / @Value("${X[:default]}")
        if t in ("annotation", "marker_annotation"):
            name_node = n.child_by_field_name("name")
            if name_node is None:
                continue
            ann_name = _text(name_node, src).split(".")[-1]

            if ann_name in _JAVA_FRAMEWORK_ANNOTATIONS:
                facts["frameworks"].append({
                    "name": _JAVA_FRAMEWORK_ANNOTATIONS[ann_name],
                    "file": rel, "line": _line(n),
                })

            if ann_name == "Value":
                args = n.child_by_field_name("arguments")
                if args is not None:
                    for c in _walk(args):
                        if c.type == "string_literal":
                            raw = _text(c, src).strip('"')
                            var_name, default = _parse_value_placeholder(raw)
                            if var_name:
                                if default is not None:
                                    facts["env_vars"]["optional"].append({
                                        "name": var_name,
                                        "default": default[:80],
                                        "file": rel, "line": _line(n),
                                    })
                                else:
                                    facts["env_vars"]["required"].append({
                                        "name": var_name,
                                        "file": rel, "line": _line(n),
                                    })
                            break

        # System.getenv("X") + SpringApplication.run(...)
        if t == "method_invocation":
            obj = n.child_by_field_name("object")
            mname = n.child_by_field_name("name")
            args = n.child_by_field_name("arguments")
            if mname is None:
                continue
            mname_txt = _text(mname, src)
            obj_txt = _text(obj, src) if obj is not None else ""

            # System.getenv("X")
            if obj_txt == "System" and mname_txt == "getenv" and args is not None:
                for c in args.children:
                    if c.type == "string_literal":
                        var_name = _text(c, src).strip('"')
                        if var_name:
                            facts["env_vars"]["required"].append({
                                "name": var_name, "file": rel, "line": _line(n),
                            })
                        break

            # SpringApplication.run(...) — strong framework evidence even
            # when @SpringBootApplication is on a different class than the
            # one with main().
            if mname_txt == "run" and obj_txt.endswith("SpringApplication"):
                facts["frameworks"].append({
                    "name": "Spring Boot", "file": rel, "line": _line(n),
                })

EXTRACTORS = {
    "python":     _extract_py,
    "javascript": _extract_js,
    "typescript": _extract_js,
    "tsx":        _extract_js,
    "go":         _extract_go,
    "java":       _extract_java,
}

def _new_facts():
    return {
        "entry_points": [],
        "frameworks": [],
        "env_vars": {"required": [], "optional": []},
        "ports": [],
        "cloud_sdk_calls": [],
        "files_scanned": 0,
    }

def _dedup_env(items, keys):
    seen = set()
    out = []
    for it in items:
        k = tuple(it.get(x, "") for x in keys)
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out

def _analyse(service_root, debug_errors=None):
    facts = _new_facts()
    if not _TS_OK or not os.path.isdir(service_root):
        return facts
    # Cache parser per language so we surface get_parser failure once, not per-file
    parser_cache = {}
    for path, ext in _iter_files(service_root):
        lang = EXT_LANG.get(ext)
        if lang not in EXTRACTORS:
            continue
        try:
            if lang not in parser_cache:
                try:
                    parser_cache[lang] = get_parser(lang)
                except Exception as e:
                    parser_cache[lang] = None
                    if debug_errors is not None:
                        debug_errors.append({
                            "stage": "get_parser",
                            "lang": lang,
                            "error": "{}: {}".format(type(e).__name__, str(e)[:200]),
                        })
            parser = parser_cache[lang]
            if parser is None:
                continue
            with open(path, "rb") as f:
                src = f.read()
            tree = parser.parse(src)
            rel = os.path.relpath(path, service_root)
            EXTRACTORS[lang](tree, src, rel, facts)
            facts["files_scanned"] += 1
        except Exception as e:
            if debug_errors is not None and len(debug_errors) < 10:
                debug_errors.append({
                    "stage": "parse_or_extract",
                    "file": path,
                    "error": "{}: {}".format(type(e).__name__, str(e)[:200]),
                })
            continue
    # Deduplicate
    facts["env_vars"]["required"] = _dedup_env(facts["env_vars"]["required"], ("name",))
    facts["env_vars"]["optional"] = _dedup_env(facts["env_vars"]["optional"], ("name",))
    facts["ports"] = _dedup_env(facts["ports"], ("value",))
    facts["frameworks"] = _dedup_env(facts["frameworks"], ("name",))
    facts["entry_points"] = _dedup_env(facts["entry_points"], ("file", "kind"))
    facts["cloud_sdk_calls"] = _dedup_env(facts["cloud_sdk_calls"], ("provider", "file"))
    return facts

def main():
    if len(sys.argv) < 2:
        service_paths = []
    else:
        try:
            service_paths = json.loads(base64.b64decode(sys.argv[1]).decode())
        except Exception:
            service_paths = []

    # Diagnostic snapshot — tells us if REPO_ROOT exists, where the clone
    # actually lives, and which service paths resolve.
    def _sample(d, limit=25):
        try:
            return sorted(os.listdir(d))[:limit]
        except Exception as e:
            return "ERR: " + type(e).__name__

    debug = {
        "repo_root":          REPO_ROOT,
        "repo_root_exists":   os.path.isdir(REPO_ROOT),
        "repo_root_contents": _sample(REPO_ROOT),
        "received_paths":     service_paths,
        "service_resolutions": [],
    }
    # If REPO_ROOT only contains one entry that's a directory, the clone
    # likely landed inside a subdir (e.g. /repo/<repo-name>).  Note that
    # in the debug output so we can adjust.
    if os.path.isdir(REPO_ROOT):
        entries = []
        try:
            entries = os.listdir(REPO_ROOT)
        except Exception:
            pass
        subdirs = [e for e in entries if os.path.isdir(os.path.join(REPO_ROOT, e))]
        if len(subdirs) == 1 and len(entries) <= 3:
            debug["likely_nested_clone"] = subdirs[0]

    out = {"tree_sitter_available": _TS_OK, "services": {}, "_debug": debug}
    debug["ts_import_error"] = _TS_IMPORT_ERR
    debug["extraction_errors"] = []
    for sp in service_paths:
        key = sp or "."
        full = REPO_ROOT if sp in ("", ".") else os.path.join(REPO_ROOT, sp)
        # Per-extension file count so we can see at a glance what's there.
        ext_counts = {}
        if os.path.isdir(full):
            for _p, _ext in _iter_files(full):
                ext_counts[_ext] = ext_counts.get(_ext, 0) + 1
        debug["service_resolutions"].append({
            "path": sp,
            "resolved": full,
            "exists": os.path.isdir(full),
            "contents": _sample(full) if os.path.isdir(full) else None,
            "code_file_counts": ext_counts,
            "total_code_files": sum(ext_counts.values()),
        })
        svc_errors = []
        out["services"][key] = _analyse(full, debug_errors=svc_errors)
        if svc_errors:
            debug["extraction_errors"].append({"service": key, "errors": svc_errors})

    # Write JSON to a file; host reads back via chunked-read helper.
    with open("/tmp/ast_output.json", "wb") as _f:
        _f.write(json.dumps(out, ensure_ascii=False).encode())
    sys.stdout.write("||AST_OUTPUT=/tmp/ast_output.json||\n")

try:
    main()
except Exception:
    tb = traceback.format_exc()
    err_doc = {
        "tree_sitter_available": _TS_OK,
        "ts_import_error":       _TS_IMPORT_ERR,
        "services":              {},
        "fatal_error":           tb[:4000],
    }
    try:
        with open("/tmp/ast_output.json", "wb") as _f:
            _f.write(json.dumps(err_doc, ensure_ascii=False).encode())
        sys.stdout.write("||AST_OUTPUT=/tmp/ast_output.json||\n")
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
'''
