"""Module B reader — AWS Amplify Gen 2 declarative backend.

Parses the `amplify/` directory of a repo to extract the cloud resources
the app declares.  Amplify Gen 2 uses a *code-first* declaration model
in TypeScript:

    // amplify/backend.ts
    import { defineBackend } from "@aws-amplify/backend";
    import { auth } from "./auth/resource";
    import { data } from "./data/resource";
    import { storage } from "./storage/resource";
    defineBackend({ auth, data, storage });

    // amplify/auth/resource.ts
    export const auth = defineAuth({
        loginWith: { email: true, externalProviders: { google: {...} } },
    });

    // amplify/data/resource.ts
    const schema = a.schema({
        Recipe:     a.model({ title: a.string() }).authorization(...),
        Ingredient: a.model({ ... }),
    });
    export const data = defineData({ schema });

    // amplify/storage/resource.ts
    export const storage = defineStorage({ name: "recipeImages", ... });

    // amplify/functions/<name>/resource.ts
    export const myFn = defineFunction({ name: "imageProcessor", ... });

Each `define*` call maps to one or more AWS resources:

  defineAuth     → cognito_user_pool
  defineData     → appsync_api + one dynamodb_table per `a.model(...)`
  defineStorage  → s3_bucket (name = .name field)
  defineFunction → lambda_function (name = .name field)

Regex over AST: Amplify config files are short and idiomatic, with the
relevant fields on one or two lines.  Real TS parsing would be more
robust but the ROI is poor — Amplify *strongly* discourages dynamic
config (it has to be statically analysable for the CDK synth step), so
regex covers the realistic surface.

Resource-name semantics
-----------------------
For `defineStorage`/`defineFunction` we capture the `.name` field as the
canonical resource name.  When `.name` is missing, we fall back to the
file path (`storage` for `amplify/storage/resource.ts`, `<dir>` for
function resources).  `defineAuth` doesn't expose a name on the call —
the resulting user pool's logical name defaults to the Amplify project
(captured separately by the agent as the repo root name).
"""
from __future__ import annotations
import re
from pathlib import PurePosixPath

from backend.orchestrator.agents.code_intelligence.declarative_iac_common import (
    DeclaredResource, FileProvider,
)


# ── Detection ────────────────────────────────────────────────────────────────

_BACKEND_CANDIDATES = (
    "amplify/backend.ts", "amplify/backend.js",
    "amplify/backend.mts", "amplify/backend.mjs",
)


def detect(file_provider: FileProvider) -> bool:
    """Return True when a recognisable Amplify Gen 2 backend file exists.

    Gen 1 (Amplify CLI / CloudFormation-based) is NOT covered — that
    style emits `amplify/backend/*` CloudFormation templates which the
    `existing_iac_detector` should pick up (and skip generation for).
    """
    for c in _BACKEND_CANDIDATES:
        if file_provider(c):
            return True
    return False


# ── Field-extraction helpers ─────────────────────────────────────────────────

_NAME_FIELD = re.compile(
    r"""\bname\s*:\s*['"]([A-Za-z_][\w\-]*)['"]""", re.MULTILINE,
)
_ENTRY_FIELD = re.compile(
    r"""\bentry\s*:\s*['"]([^'"]+)['"]""", re.MULTILINE,
)
_RUNTIME_FIELD = re.compile(
    r"""\bruntime\s*:\s*['"]?(\d+)['"]?""", re.MULTILINE,
)


def _extract_kw_string(body: str, key: str) -> str:
    """Pull a `key: 'value'` or `key: "value"` from a JS/TS object body.
    Returns "" when not found.  Handles single-line forms only — that's
    what Amplify generates and what users typically write."""
    m = re.search(rf"""\b{re.escape(key)}\s*:\s*['"]([^'"]+)['"]""", body)
    return m.group(1) if m else ""


def _extract_string_array(body: str, key: str) -> list[str]:
    """Pull a `key: ['a', 'b']` array; tolerates trailing commas and
    mixed quote styles."""
    m = re.search(
        rf"""\b{re.escape(key)}\s*:\s*\[([^\]]*)\]""", body, re.DOTALL,
    )
    if not m:
        return []
    items = re.findall(r"""['"]([^'"]+)['"]""", m.group(1))
    return items


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


# ── Per-feature parsers ──────────────────────────────────────────────────────

_DEFINE_AUTH = re.compile(r"\bdefineAuth\s*\(", re.MULTILINE)
_DEFINE_DATA = re.compile(r"\bdefineData\s*\(", re.MULTILINE)
_DEFINE_STORAGE = re.compile(r"\bdefineStorage\s*\(", re.MULTILINE)
_DEFINE_FUNCTION = re.compile(r"\bdefineFunction\s*\(", re.MULTILINE)
_A_MODEL = re.compile(
    r"""\b([A-Z][A-Za-z0-9_]*)\s*:\s*a\.model\s*\(""", re.MULTILINE,
)
_A_SCHEMA = re.compile(r"\ba\.schema\s*\(", re.MULTILINE)
# Custom resolver handler — backs an `a.query()` / `a.mutation()` field
# with a Lambda function.  Amplify deploys `entry` as a real Lambda, so
# it's a `lambda_function` resource (and whatever cloud SDK that file
# calls — Bedrock, S3, … — is resolved separately by scanning `entry`).
#   askBedrock: a.query()...handler(a.handler.custom({ entry: "./bedrock.js", dataSource: "bedrockDS" }))
_HANDLER_CUSTOM = re.compile(r"""a\.handler\.custom\s*\(\s*\{""", re.MULTILINE)
# defineAuth's `externalProviders` field — Cognito federated identities.
# `externalProviders` body contains nested braces (`google: {}`), so a
# simple `[^}]*` greedy match stops at the first inner closer.  We grab
# a fixed-size window after the key and look for provider keywords
# within — robust enough for the realistic Amplify config surface.
_EXTERNAL_PROVIDERS = re.compile(
    r"""externalProviders\s*:\s*\{""", re.DOTALL,
)
_EXTERNAL_PROVIDERS_WINDOW = 1500


def _parse_auth(file_path: str, content: str) -> list[DeclaredResource]:
    if not _DEFINE_AUTH.search(content):
        return []
    out: list[DeclaredResource] = []
    m = _DEFINE_AUTH.search(content)
    line = _line_of(content, m.start()) if m else 1
    body_start = m.end() if m else 0
    # Cheap "object body" capture — Amplify configs are small.
    body = content[body_start:body_start + 4000]
    login_email = "loginWith" in body and ("email: true" in body or "email:true" in body)
    login_phone = "phone: true" in body or "phone:true" in body
    ext_providers: list[str] = []
    pm = _EXTERNAL_PROVIDERS.search(body)
    if pm:
        # Scan a fixed window past `externalProviders: {` for provider
        # keywords — robust to nested `google: {}` braces that defeat a
        # simple `[^}]*` capture.
        window = body[pm.end(): pm.end() + _EXTERNAL_PROVIDERS_WINDOW]
        for prov in re.findall(r"\b(google|facebook|apple|oidc|saml|signInWithApple)\b", window):
            if prov not in ext_providers:
                ext_providers.append(prov)
    out.append(DeclaredResource(
        kind="cognito_user_pool",
        provider="aws",
        resource_name="",   # Amplify generates the pool name from project
        iam_actions=("cognito-idp:AdminCreateUser", "cognito-idp:AdminInitiateAuth", "cognito-idp:ListUsers"),
        file=file_path,
        line=line,
        snippet="defineAuth({...})",
        sdk_label="amplify.auth",
        properties={
            "login_email":      str(login_email),
            "login_phone":      str(login_phone),
            "external_providers": ",".join(ext_providers),
        },
    ))
    return out


def _parse_data(file_path: str, content: str) -> list[DeclaredResource]:
    if not _DEFINE_DATA.search(content) and not _A_SCHEMA.search(content):
        return []
    out: list[DeclaredResource] = []
    api_line = 1
    m = _DEFINE_DATA.search(content)
    if m:
        api_line = _line_of(content, m.start())

    # Custom resolver handlers (`a.handler.custom({ entry, dataSource })`).
    # IMPORTANT: this is an AppSync *JS resolver* attached to a data
    # source — NOT a Lambda.  The Amplify GenAI pattern uses an HTTP data
    # source to Bedrock and the entry file is request/response resolver
    # code (`resourcePath: "/model/.../invoke"`), so no Lambda is
    # deployed.  We therefore do NOT emit a lambda_function; instead we
    # record the entry paths on the AppSync resource so the orchestrator
    # can fetch + scan them and emit whatever backing resource the
    # resolver actually reaches (bedrock_model, an HTTP endpoint, …).
    base_dir = PurePosixPath(file_path).parent
    resolver_entries: list[str] = []
    for hm in _HANDLER_CUSTOM.finditer(content):
        body = content[hm.end():hm.end() + 600]
        entry = _extract_kw_string(body, "entry")
        if not entry:
            continue
        entry_norm = entry.lstrip("./")
        entry_path = str(base_dir / entry_norm) if entry_norm else ""
        if entry_path and entry_path not in resolver_entries:
            resolver_entries.append(entry_path)

    # AppSync API itself.  `backed_by` reflects what the schema declares:
    # DynamoDB when there are a.model()s, otherwise "custom" (resolver /
    # HTTP data sources only — recipe-ai's AppSync→Bedrock shape).
    _has_models = bool(_A_MODEL.search(content))
    api_props: dict = {"backed_by": "dynamodb" if _has_models else "custom"}
    if resolver_entries:
        api_props["resolver_entries"] = ",".join(resolver_entries)
    out.append(DeclaredResource(
        kind="appsync_api",
        provider="aws",
        resource_name="",
        iam_actions=("appsync:GraphQL",),
        file=file_path,
        line=api_line,
        snippet="defineData({ schema })",
        sdk_label="amplify.data",
        properties=api_props,
    ))
    # One DynamoDB table per `a.model("Name", ...)`.
    seen_models: set[str] = set()
    for mm in _A_MODEL.finditer(content):
        model_name = mm.group(1)
        if model_name in seen_models:
            continue
        seen_models.add(model_name)
        out.append(DeclaredResource(
            kind="dynamodb_table",
            provider="aws",
            resource_name=model_name,
            iam_actions=("dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query",
                         "dynamodb:Scan", "dynamodb:UpdateItem", "dynamodb:DeleteItem"),
            file=file_path,
            line=_line_of(content, mm.start()),
            snippet=f"{model_name}: a.model({{...}})",
            sdk_label="amplify.data.model",
            properties={"backing_for": "appsync"},
        ))

    return out


def _parse_storage(file_path: str, content: str) -> list[DeclaredResource]:
    out: list[DeclaredResource] = []
    for m in _DEFINE_STORAGE.finditer(content):
        body = content[m.end():m.end() + 2000]
        name = _extract_kw_string(body, "name")
        access_mode = _extract_kw_string(body, "access")
        if not name:
            # Derive from path: amplify/storage/resource.ts → "storage".
            name = PurePosixPath(file_path).parent.name or "storage"
        out.append(DeclaredResource(
            kind="s3_bucket",
            provider="aws",
            resource_name=name,
            iam_actions=("s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"),
            file=file_path,
            line=_line_of(content, m.start()),
            snippet=f"defineStorage({{ name: '{name}' }})",
            sdk_label="amplify.storage",
            properties={"access_mode": access_mode} if access_mode else {},
        ))
    return out


def _parse_function(file_path: str, content: str) -> list[DeclaredResource]:
    out: list[DeclaredResource] = []
    for m in _DEFINE_FUNCTION.finditer(content):
        body = content[m.end():m.end() + 2000]
        name = _extract_kw_string(body, "name")
        entry = _extract_kw_string(body, "entry")
        runtime_m = _RUNTIME_FIELD.search(body)
        runtime = runtime_m.group(1) if runtime_m else ""
        if not name:
            # Functions live at amplify/functions/<dir>/resource.ts —
            # the dir basename is the conventional name.
            name = PurePosixPath(file_path).parent.name or "function"
        props: dict = {}
        if entry:
            props["entry"] = entry
        if runtime:
            props["nodejs_runtime"] = runtime
        out.append(DeclaredResource(
            kind="lambda_function",
            provider="aws",
            resource_name=name,
            iam_actions=("lambda:InvokeFunction",),
            file=file_path,
            line=_line_of(content, m.start()),
            snippet=f"defineFunction({{ name: '{name}' }})",
            sdk_label="amplify.function",
            properties=props,
        ))
    return out


# ── Top-level walker ─────────────────────────────────────────────────────────

# Conventional Amplify resource-file locations.  Backend.ts itself is
# also parsed because users sometimes inline simple resources there.
_RESOURCE_FILES = (
    "amplify/backend.ts", "amplify/backend.js",
    "amplify/auth/resource.ts", "amplify/auth/resource.js",
    "amplify/data/resource.ts", "amplify/data/resource.js",
    "amplify/storage/resource.ts", "amplify/storage/resource.js",
)


def read(
    file_provider: FileProvider,
    *,
    extra_function_dirs: tuple[str, ...] = (),
) -> list[DeclaredResource]:
    """Walk the Amplify directory layout and return every declared
    resource.  `extra_function_dirs` lets the caller pre-discover
    `amplify/functions/*` subdirectories (we can't enumerate without
    filesystem access — the agent passes the list from its repo walk).
    """
    if not detect(file_provider):
        return []
    found: list[DeclaredResource] = []
    for path in _RESOURCE_FILES:
        content = file_provider(path)
        if not content:
            continue
        # Every parser is cheap and pattern-narrow — let them all run on
        # every file (defineFunction in backend.ts is supported by
        # Amplify, etc.).
        found.extend(_parse_auth(path, content))
        found.extend(_parse_data(path, content))
        found.extend(_parse_storage(path, content))
        found.extend(_parse_function(path, content))
    # Function resource files in amplify/functions/<name>/resource.ts.
    for fn_dir in extra_function_dirs:
        for suffix in ("resource.ts", "resource.js"):
            path = f"amplify/functions/{fn_dir}/{suffix}"
            content = file_provider(path)
            if not content:
                continue
            found.extend(_parse_function(path, content))
    # Dedupe by (kind, provider, name): if backend.ts and the per-feature
    # file both declare the same thing, the per-feature wins (later in
    # the list, by file walk order, but we want first-seen to be more
    # specific).  Keep first occurrence with non-empty name.
    seen: dict[tuple[str, str, str], DeclaredResource] = {}
    for r in found:
        k = (r.kind, r.provider, r.resource_name)
        existing = seen.get(k)
        if existing is None:
            seen[k] = r
        elif not existing.resource_name and r.resource_name:
            seen[k] = r
    return list(seen.values())
