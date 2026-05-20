"""Sandbox-side per-service metadata parser.

Reads each service's Dockerfile + primary manifest INSIDE the sandbox and
extracts language / framework / entry-point / ports / runtime-version,
plus the raw Dockerfile text (so the host-side dockerfile_parser can do
the richer base-image / multi-stage / workdir / healthcheck extraction).

Replaces the old inline `_parse_lines` script that was written via a
single-shot `python3 -c "open(...).write(b64decode(b'...'))"` expression.
That mechanism is unreliable: ACI joins argv with spaces and runs the
result through /bin/sh -c, so the `+` characters in the standard-base64
payload were URL-decoded to spaces, corrupting the written script — the
interpreter then errored out with ~191 bytes of traceback and no `||`
sentinel, forcing a GitHub-API fallback on every single run.

Now baked into the image at /opt/helex/scripts/svc_parse.py and invoked
directly with a URL-safe-base64 argv token (same pattern as
ast_extract / scip_index / config_collect / edge_finder).

argv[1]: urlsafe-b64( json({"services": {name: path}, "df_paths": {name: path}}) )
stdout : ||GZ:<gzip+b64 of {name: {language, framework, ...}}>||
"""

import sys
import os
import json
import base64
import gzip
import glob
import traceback

REPO_ROOT = "/repo"
MANIFEST_BYTES = 3000
DOCKERFILE_BYTES = 8000

# Base-image prefix → language
_FROM_LANG = {
    "golang": "Go", "python": "Python", "node": "JavaScript",
    "oven/bun": "JavaScript", "denoland/deno": "TypeScript",
    "eclipse-temurin": "Java", "openjdk": "Java", "amazoncorretto": "Java",
    "gcr.io/distroless/java": "Java", "bellsoft/liberica": "Java",
    "azul/zulu": "Java", "gradle": "Java", "maven": "Java",
    "mcr.microsoft.com/dotnet": "C#", "dotnet/aspnet": "C#",
    "dotnet/runtime": "C#", "dotnet/sdk": "C#",
    "rust": "Rust", "php": "PHP", "ruby": "Ruby",
    "elixir": "Elixir", "hexpm/elixir": "Elixir", "erlang": "Erlang",
    "kotlin": "Kotlin", "swift": "Swift", "gcc": "C++", "clang": "C++",
    "scala": "Scala", "pytorch/pytorch": "Python",
    "tensorflow/tensorflow": "Python",
}

# Infrastructure images that aren't the service's own runtime (sidecars,
# datastores, proxies) — a FROM on one of these should NOT set the language.
_INFRA_PREFIXES = (
    "nginx:", "nginx@", "envoyproxy/", "traefik:", "traefik@", "haproxy:",
    "jaegertracing/", "prom/", "grafana/", "otel/",
    "ghcr.io/open-telemetry/", "ghcr.io/open-feature/",
    "postgres:", "postgres@", "mysql:", "mysql@", "mariadb:", "mongo:",
    "cassandra:", "couchdb:", "neo4j:", "redis:", "redis@", "memcached:",
    "valkey/", "opensearchproject/", "elasticsearch:", "bitnami/kafka",
    "confluentinc/", "apache/kafka", "rabbitmq:", "nats:", "minio/",
    "vault:", "consul:", "influxdb:", "telegraf:",
)

# Manifest filename → {dependency-substring: framework}
_MANIFEST_FRAMEWORK = {
    "requirements.txt": {"fastapi": "FastAPI", "flask": "Flask",
                         "django": "Django", "grpc": "gRPC",
                         "locust": "Locust"},
    "pyproject.toml":   {"fastapi": "FastAPI", "flask": "Flask",
                         "django": "Django"},
    # Keys are matched as substrings of the raw package.json text.  Short
    # names are QUOTED ("react" not react) so `"next"` matches the `next`
    # dependency but NOT `next-themes`/`@types/react` etc.  Order matters:
    # first hit wins → specific meta-frameworks/servers before generic
    # SPA libs (Next/Nuxt/Remix apps also depend on react/vue).
    "package.json":     {'"@nestjs/core"': "NestJS",
                         '"@remix-run': "Remix",
                         '"@sveltejs/kit"': "SvelteKit",
                         '"solid-start"': "SolidStart",
                         '"next"': "Next.js", '"nuxt"': "Nuxt",
                         '"astro"': "Astro", '"gatsby"': "Gatsby",
                         '"@angular/core"': "Angular",
                         '"express"': "Express", '"fastify"': "Fastify",
                         '"@hapi/hapi"': "Hapi", '"koa"': "Koa",
                         '"svelte"': "Svelte", '"solid-js"': "Solid",
                         '"vue"': "Vue", '"preact"': "Preact",
                         '"react"': "React"},
    "go.mod":           {"gin-gonic/gin": "Gin", "labstack/echo": "Echo",
                         "gofiber/fiber": "Fiber",
                         "google.golang.org/grpc": "gRPC"},
    "Cargo.toml":       {"actix-web": "Actix-Web", "rocket": "Rocket",
                         "axum": "Axum", "tonic": "Tonic"},
    "pom.xml":          {"spring-boot": "Spring Boot", "quarkus": "Quarkus",
                         "micronaut": "Micronaut"},
    "build.gradle":     {"org.springframework.boot": "Spring Boot",
                         "quarkus": "Quarkus"},
    "build.gradle.kts": {"org.springframework.boot": "Spring Boot",
                         "quarkus": "Quarkus"},
    "Gemfile":          {"rails": "Rails", "sinatra": "Sinatra"},
    "composer.json":    {"laravel/framework": "Laravel",
                         "symfony/": "Symfony"},
    "mix.exs":          {"phoenix": "Phoenix", "plug": "Plug"},
}

# Manifest filename → language (when the Dockerfile FROM didn't reveal it)
_MANIFEST_LANG = {
    "mix.exs": "Elixir", "Gemfile": "Ruby", "Cargo.toml": "Rust",
    "go.mod": "Go", "CMakeLists.txt": "C++", "composer.json": "PHP",
    "build.gradle": "Java", "build.gradle.kts": "Kotlin",
}

_MANIFEST_NAMES = [
    "requirements.txt", "pyproject.toml", "package.json", "go.mod",
    "CMakeLists.txt", "Cargo.toml", "pom.xml", "build.gradle",
    "build.gradle.kts", "Gemfile", "composer.json", "mix.exs",
]

# RUN-command substrings that look like a real build step
_BUILD_KEYWORDS = [
    "npm run", "npm ci", "go build", "cargo build", "mvn", "gradlew",
    "dotnet build", "mix release", "pip install -r", "yarn build",
    "pnpm build",
]

# language → ARG name commonly used to pin the runtime version
_VERSION_ARG = {
    "Elixir": "ELIXIR_VERSION", "Python": "PYTHON_VERSION",
    "Go": "GO_VERSION", "Java": "JAVA_VERSION", "Ruby": "RUBY_VERSION",
    "PHP": "PHP_VERSION", "Rust": "RUST_VERSION", "C#": "DOTNET_VERSION",
    "JavaScript": "NODE_VERSION", "TypeScript": "NODE_VERSION",
}


def _parse_dockerfile(text):
    """Return (language, framework, entry_point, start_command,
    build_command, runtime_version, exposed_ports)."""
    lg = fw = ep = sc = bc = rv = ""
    pts = []
    arg_versions = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        up = line.upper()

        if up.startswith("ARG ") and "=" in line[4:]:
            k, v = line[4:].split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k.endswith("_VERSION") and v and v[0].isdigit():
                arg_versions[k] = v

        elif up.startswith("FROM ") and not lg:
            rest = line[5:].split()
            img = next((t for t in rest if not t.startswith("--")), "")
            il = img.lower()
            for pfx in ("docker.io/library/", "docker.io/"):
                if il.startswith(pfx):
                    il = il[len(pfx):]
                    break
            if not any(il.startswith(p) for p in _INFRA_PREFIXES):
                for pfx, lang in _FROM_LANG.items():
                    if il.startswith(pfx):
                        lg = lang
                        if ":" in il:
                            tag = il.split(":")[1].split("-")[0]
                            if tag.startswith("${") and tag.endswith("}"):
                                rv = arg_versions.get(tag[2:-1], "")
                            elif tag and tag[0].isdigit():
                                rv = tag
                        break

        elif up.startswith("EXPOSE "):
            for tok in line[7:].split():
                p = tok.split("/")[0]
                if p.isdigit() and int(p) not in pts:
                    pts.append(int(p))

        elif up.startswith("RUN ") and not bc:
            cmd = line[4:].strip()
            if (not cmd.startswith(("apt-get", "apt ", "apk ", "yum ", "dnf "))
                    and any(kw in cmd for kw in _BUILD_KEYWORDS)):
                bc = cmd[:200]

        elif up.startswith("ENTRYPOINT "):
            try:
                parts = json.loads(line[11:])
                ep = " ".join(str(p) for p in parts)
                sc = ep
            except Exception:
                ep = line[11:].strip()
                sc = ep

        elif up.startswith("CMD ") and not sc:
            try:
                parts = json.loads(line[4:])
                sc = " ".join(str(p) for p in parts)
                ep = ep or sc
            except Exception:
                sc = line[4:].strip()
                ep = ep or sc

    return lg, fw, ep, sc, bc, rv, pts, arg_versions


def _read_manifest(service_path):
    """Return (manifest_text, manifest_filename) for the first manifest found."""
    for mf in _MANIFEST_NAMES:
        try:
            with open(os.path.join(REPO_ROOT, service_path, mf)) as f:
                return f.read(MANIFEST_BYTES), mf
        except OSError:
            continue
    # .NET project files have arbitrary names
    for f in glob.glob(os.path.join(REPO_ROOT, service_path, "*.csproj")):
        try:
            with open(f) as fp:
                return fp.read(MANIFEST_BYTES), os.path.basename(f)
        except OSError:
            continue
    return "", ""


def _analyse(name, service_path, dockerfile_rel):
    lg = fw = ep = sc = bc = rv = ""
    pts = []
    arg_versions = {}
    dockerfile_text = ""

    # ── Dockerfile ────────────────────────────────────────────────────────
    try:
        with open(os.path.join(REPO_ROOT, dockerfile_rel)) as f:
            dockerfile_text = f.read()
        lg, fw, ep, sc, bc, rv, pts, arg_versions = _parse_dockerfile(
            dockerfile_text
        )
    except OSError:
        pass

    # ── Manifest (framework + language fallback) ──────────────────────────
    manifest_text, manifest_file = _read_manifest(service_path)
    if manifest_text and manifest_file:
        for kw, framework in _MANIFEST_FRAMEWORK.get(manifest_file, {}).items():
            if kw.lower() in manifest_text.lower():
                fw = framework
                break
        if manifest_file in _MANIFEST_LANG:
            ml = _MANIFEST_LANG[manifest_file]
            if not lg:
                lg = ml
            elif manifest_file == "build.gradle.kts" and lg == "Java":
                lg = "Kotlin"
        if not lg and manifest_file.endswith(".csproj"):
            lg = "C#"

    if manifest_file == "package.json" and lg not in ("JavaScript", "TypeScript"):
        lg = "JavaScript"
    if lg == "JavaScript":
        if ("tsconfig.json" in dockerfile_text.lower()
                or (manifest_text and "typescript" in manifest_text.lower())):
            lg = "TypeScript"

    if lg and not rv:
        an = _VERSION_ARG.get(lg)
        if an and arg_versions.get(an):
            rv = arg_versions[an]

    return {
        "language":        lg,
        "framework":       fw,
        "entry_point":     ep,
        "start_command":   sc,
        "build_command":   bc,
        "exposed_ports":   pts,
        "runtime_version": rv,
        "manifest_file":   manifest_file,
        # Raw Dockerfile text for the host-side dockerfile_parser.
        "dockerfile":      dockerfile_text[:DOCKERFILE_BYTES],
    }


def main():
    if len(sys.argv) < 2:
        spec = {"services": {}, "df_paths": {}}
    else:
        try:
            spec = json.loads(base64.urlsafe_b64decode(sys.argv[1]).decode())
        except Exception:
            spec = {"services": {}, "df_paths": {}}

    services = spec.get("services") or {}
    df_paths = spec.get("df_paths") or {}

    res = {}
    for name, svc_path in services.items():
        df_rel = df_paths.get(name) or (svc_path.rstrip("/") + "/Dockerfile")
        try:
            res[name] = _analyse(name, svc_path, df_rel)
        except Exception as e:
            res[name] = {
                "language": "", "framework": "", "entry_point": "",
                "start_command": "", "build_command": "", "exposed_ports": [],
                "runtime_version": "", "manifest_file": "", "dockerfile": "",
                "error": "{}: {}".format(type(e).__name__, str(e)[:200]),
            }

    payload = base64.b64encode(
        gzip.compress(json.dumps(res, ensure_ascii=False).encode(),
                      compresslevel=6)
    ).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i + 160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")


try:
    main()
except Exception:
    tb = traceback.format_exc()
    err_doc = {"fatal_error": tb[:4000]}
    try:
        payload = base64.b64encode(
            gzip.compress(json.dumps(err_doc).encode())
        ).decode()
        sys.stdout.write("||GZ:")
        for i in range(0, len(payload), 160):
            sys.stdout.write(payload[i:i + 160])
            sys.stdout.write("\n")
        sys.stdout.write("||\n")
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
