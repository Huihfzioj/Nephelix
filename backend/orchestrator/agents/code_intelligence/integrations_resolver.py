"""Phase 2 / Track F — Auth / Feature-Flag / Secrets-Backend Resolver.

Three loosely related outputs share one resolver so a single sandbox
grep covers all of them:

  1. `ArchitectureReport.auth_providers`          (list[AuthProvider])
  2. `ArchitectureReport.feature_flag_backends`   (list[FeatureFlagBackend])
  3. `ArchitectureReport.secrets_backend`         (SecretsBackend enum)

`secrets_backend` is *derived*, not detected — it reads the
`CloudResourceRef` entries the cloud_sdk_resolver (Track A) already
produced, plus any direct HashiCorp Vault references in the source.
The first non-NONE backend wins; ties resolve by reference count then
alphabetical order.
"""
from __future__ import annotations
from dataclasses import dataclass
from collections import Counter
import re
from typing import Callable, Iterable

from backend.shared.schemas.pipeline_state import (
    AuthProvider, FeatureFlagBackend, SecretsBackend,
    CloudResourceRef, CodeReference, ServiceInfo,
)


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class IntegrationHit:
    bucket:    str             # "auth" | "flag" | "vault"
    name:      str             # provider key, e.g. "cognito" / "auth0" / "launchdarkly"
    file:      str
    line:      int
    sdk_label: str             # "boto3.cognito", "@auth0/auth0-react", …
    snippet:   str = ""


# ── Patterns ────────────────────────────────────────────────────────────────
# Each entry: (regex, bucket, provider_key, sdk_label).  Cloud-native
# providers carry the provider key the schema uses; third-party SaaS use
# the SaaS name verbatim.

_PATTERNS: tuple[tuple[str, str, str, str], ...] = (
    # ── Auth: AWS Cognito ──────────────────────────────────────────
    (r"""boto3\.client\(\s*['"]cognito-(?:idp|identity)['"]""",
        "auth", "cognito", "boto3.cognito"),
    (r"""['"]@aws-sdk/client-cognito-identity-provider['"]""",
        "auth", "cognito", "@aws-sdk.cognito"),
    (r"""CognitoIdentityProviderClient""",
        "auth", "cognito", "@aws-sdk.cognito.client"),
    (r"""\baws-amplify/auth\b""",
        "auth", "cognito", "aws-amplify"),

    # ── Auth: Auth0 ────────────────────────────────────────────────
    (r"""['"]@auth0/(?:auth0-react|auth0-spa-js|nextjs-auth0|auth0-vue|auth0-angular)['"]""",
        "auth", "auth0", "@auth0.sdk"),
    (r"""\bfrom\s+auth0\b""",
        "auth", "auth0", "auth0.python"),
    (r"""\bauth0-python\b""",
        "auth", "auth0", "auth0.python.pkg"),
    (r"""\bAUTH0_(?:DOMAIN|CLIENT_ID|CLIENT_SECRET|AUDIENCE)\b""",
        "auth", "auth0", "auth0.env"),

    # ── Auth: Okta ─────────────────────────────────────────────────
    (r"""['"]@okta/(?:okta-react|okta-auth-js|okta-vue|okta-angular)['"]""",
        "auth", "okta", "@okta.sdk"),
    (r"""\bokta-jwt-verifier\b""",
        "auth", "okta", "okta.jwt"),
    (r"""\bfrom\s+okta\b""",
        "auth", "okta", "okta.python"),
    (r"""\bOKTA_(?:DOMAIN|CLIENT_ID|ISSUER)\b""",
        "auth", "okta", "okta.env"),

    # ── Auth: Firebase Auth ────────────────────────────────────────
    (r"""\bimport\s+firebase_admin\b""",
        "auth", "firebase", "firebase.admin.python"),
    (r"""['"]firebase-admin['"]""",
        "auth", "firebase", "firebase.admin.node"),
    (r"""['"]firebase/auth['"]""",
        "auth", "firebase", "firebase.client"),
    (r"""getAuth\s*\(\s*(?:firebase|app)?\s*\)""",
        "auth", "firebase", "firebase.client.getAuth"),

    # ── Auth: Azure AD / Microsoft Identity (MSAL) ─────────────────
    (r"""['"]@azure/msal-(?:browser|node|react)['"]""",
        "auth", "azure_ad", "msal.js"),
    (r"""\bimport\s+msal\b""",
        "auth", "azure_ad", "msal.python"),
    (r"""\bAZURE_AD_(?:CLIENT_ID|TENANT_ID)\b""",
        "auth", "azure_ad", "azure_ad.env"),

    # ── Auth: Keycloak ─────────────────────────────────────────────
    (r"""['"]keycloak-js['"]""",
        "auth", "keycloak", "keycloak.js"),
    (r"""\bfrom\s+keycloak\b""",
        "auth", "keycloak", "keycloak.python"),
    (r"""\bKEYCLOAK_(?:REALM|CLIENT_ID|URL|SERVER_URL)\b""",
        "auth", "keycloak", "keycloak.env"),

    # ── Auth: Clerk ────────────────────────────────────────────────
    (r"""['"]@clerk/(?:nextjs|clerk-react|clerk-sdk-node|fastify)['"]""",
        "auth", "clerk", "clerk.sdk"),
    (r"""\bCLERK_(?:SECRET_KEY|PUBLISHABLE_KEY)\b""",
        "auth", "clerk", "clerk.env"),

    # ── Auth: Supabase Auth ────────────────────────────────────────
    (r"""['"]@supabase/supabase-js['"]""",
        "auth", "supabase", "supabase.js"),
    (r"""\bsupabase\.auth\b""",
        "auth", "supabase", "supabase.client.auth"),
    (r"""\bSUPABASE_(?:URL|ANON_KEY|SERVICE_ROLE_KEY)\b""",
        "auth", "supabase", "supabase.env"),

    # ── Auth: WorkOS ───────────────────────────────────────────────
    (r"""['"]@workos-inc/node['"]""",
        "auth", "workos", "workos.node"),
    (r"""\bfrom\s+workos\b""",
        "auth", "workos", "workos.python"),
    (r"""\bWORKOS_API_KEY\b""",
        "auth", "workos", "workos.env"),

    # ── Feature flags ──────────────────────────────────────────────
    # LaunchDarkly
    (r"""['"]launchdarkly-node-server-sdk['"]""",
        "flag", "launchdarkly", "ld.node"),
    (r"""['"]launchdarkly-js-client-sdk['"]""",
        "flag", "launchdarkly", "ld.js"),
    (r"""\blaunchdarkly\.LDClient\b""",
        "flag", "launchdarkly", "ld.python"),
    (r"""\bimport\s+ldclient\b""",
        "flag", "launchdarkly", "ld.python.client"),
    (r"""\bLD_SDK_KEY\b""",
        "flag", "launchdarkly", "ld.env"),

    # Flagsmith
    (r"""['"]flagsmith['"]""",
        "flag", "flagsmith", "flagsmith.node"),
    (r"""\bfrom\s+flagsmith\b""",
        "flag", "flagsmith", "flagsmith.python"),
    (r"""\bFLAGSMITH_(?:ENVIRONMENT|API_URL)\b""",
        "flag", "flagsmith", "flagsmith.env"),

    # Unleash
    (r"""['"]unleash-client['"]""",
        "flag", "unleash", "unleash.node"),
    (r"""\bfrom\s+UnleashClient\b""",
        "flag", "unleash", "unleash.python"),
    (r"""\bUNLEASH_(?:URL|API_TOKEN)\b""",
        "flag", "unleash", "unleash.env"),

    # Optimizely
    (r"""['"]@optimizely/(?:optimizely-sdk|react-sdk)['"]""",
        "flag", "optimizely", "optimizely.sdk"),
    (r"""\bfrom\s+optimizely\b""",
        "flag", "optimizely", "optimizely.python"),

    # ConfigCat
    (r"""['"]configcat-(?:js|node)['"]""",
        "flag", "configcat", "configcat.js"),
    (r"""\bimport\s+configcatclient\b""",
        "flag", "configcat", "configcat.python"),

    # Split.io
    (r"""['"]@splitsoftware/splitio['"]""",
        "flag", "split", "split.io.node"),
    (r"""\bfrom\s+splitio\b""",
        "flag", "split", "split.io.python"),

    # Statsig
    (r"""['"]statsig-(?:node|react)['"]""",
        "flag", "statsig", "statsig.sdk"),

    # ── HashiCorp Vault ────────────────────────────────────────────
    (r"""\bimport\s+hvac\b""",
        "vault", "vault", "vault.python.hvac"),
    (r"""\bhvac\.Client\b""",
        "vault", "vault", "vault.python.hvac.client"),
    (r"""['"]node-vault['"]""",
        "vault", "vault", "vault.node"),
    (r"""\bVAULT_(?:ADDR|TOKEN|NAMESPACE)\b""",
        "vault", "vault", "vault.env"),
    (r"""vault\.read\s*\(\s*['"]secret/""",
        "vault", "vault", "vault.read.secret_path"),
)


# Self-hosted providers — these may need a relay/proxy deployment when used
# without the SaaS edge.  Unleash and Flagsmith are the canonical examples.
_FLAGS_NEEDING_RELAY = {"unleash", "flagsmith"}

# Cloud-native auth providers — provisionable by the platform.
_CLOUD_NATIVE_AUTH = {"cognito", "azure_ad", "firebase"}


# ── Mega-pattern ─────────────────────────────────────────────────────────────

_GREP_TRIGGERS: tuple[str, ...] = (
    # Auth
    r"boto3\.client\(\s*['\"]cognito-",
    r"@aws-sdk/client-cognito",
    r"CognitoIdentityProviderClient",
    r"aws-amplify/auth",
    r"@auth0/",
    r"from\s+auth0\b", r"auth0-python",
    r"\bAUTH0_(?:DOMAIN|CLIENT_ID|CLIENT_SECRET|AUDIENCE)\b",
    r"@okta/", r"okta-jwt-verifier", r"from\s+okta\b",
    r"\bOKTA_(?:DOMAIN|CLIENT_ID|ISSUER)\b",
    r"import\s+firebase_admin\b", r"firebase-admin",
    r"firebase/auth", r"getAuth\(",
    r"@azure/msal-", r"import\s+msal\b",
    r"\bAZURE_AD_(?:CLIENT_ID|TENANT_ID)\b",
    r"keycloak-js", r"from\s+keycloak\b",
    r"\bKEYCLOAK_",
    r"@clerk/", r"\bCLERK_(?:SECRET_KEY|PUBLISHABLE_KEY)\b",
    r"@supabase/supabase-js", r"supabase\.auth\b",
    r"\bSUPABASE_(?:URL|ANON_KEY|SERVICE_ROLE_KEY)\b",
    r"@workos-inc/node", r"from\s+workos\b", r"\bWORKOS_API_KEY\b",
    # Feature flags
    r"launchdarkly-node-server-sdk", r"launchdarkly-js-client-sdk",
    r"launchdarkly\.LDClient", r"import\s+ldclient\b", r"\bLD_SDK_KEY\b",
    r"['\"]flagsmith['\"]", r"from\s+flagsmith\b", r"\bFLAGSMITH_",
    r"unleash-client", r"from\s+UnleashClient\b", r"\bUNLEASH_",
    r"@optimizely/", r"from\s+optimizely\b",
    r"configcat-(?:js|node)", r"import\s+configcatclient\b",
    r"@splitsoftware/splitio", r"from\s+splitio\b",
    r"statsig-(?:node|react)",
    # Vault
    r"import\s+hvac\b", r"hvac\.Client\b",
    r"['\"]node-vault['\"]",
    r"\bVAULT_(?:ADDR|TOKEN|NAMESPACE)\b",
    r"vault\.read\(['\"]secret/",
)


def build_grep_megapattern() -> str:
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED = tuple(
    (re.compile(p), bucket, key, label) for p, bucket, key, label in _PATTERNS
)


def scan_text(text: str, file: str) -> list[IntegrationHit]:
    out: list[IntegrationHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        for regex, bucket, key, label in _COMPILED:
            if regex.search(line):
                out.append(IntegrationHit(
                    bucket=bucket, name=key, file=file, line=lineno,
                    sdk_label=label, snippet=line[:200],
                ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[IntegrationHit]:
    out: list[IntegrationHit] = []
    for raw in lines:
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        filepath, lineno_s, content = parts
        try:
            base_line = int(lineno_s)
        except ValueError:
            continue
        for h in scan_text(content, filepath):
            h.line = base_line
            out.append(h)
    return out


# ── Aggregation ──────────────────────────────────────────────────────────────

def _refs_by_provider(
    hits: list[IntegrationHit], bucket: str,
    hit_to_service: Callable[[IntegrationHit], str],
) -> dict[str, list[CodeReference]]:
    """Group hits in one bucket by provider key, attaching service names."""
    refs: dict[str, list[CodeReference]] = {}
    for h in hits:
        if h.bucket != bucket:
            continue
        refs.setdefault(h.name, []).append(CodeReference(
            service_name=hit_to_service(h) or "(unknown)",
            file=h.file, line=h.line, snippet=h.snippet,
        ))
    return refs


def resolve_auth(
    hits: list[IntegrationHit],
    hit_to_service: Callable[[IntegrationHit], str],
) -> list[AuthProvider]:
    refs = _refs_by_provider(hits, "auth", hit_to_service)
    out = [
        AuthProvider(
            provider=key,
            references=rs,
            is_cloud_native=(key in _CLOUD_NATIVE_AUTH),
        )
        for key, rs in refs.items()
    ]
    out.sort(key=lambda p: p.provider)
    return out


def resolve_feature_flags(
    hits: list[IntegrationHit],
    hit_to_service: Callable[[IntegrationHit], str],
) -> list[FeatureFlagBackend]:
    refs = _refs_by_provider(hits, "flag", hit_to_service)
    out = [
        FeatureFlagBackend(
            provider=key,
            references=rs,
            needs_relay=(key in _FLAGS_NEEDING_RELAY),
        )
        for key, rs in refs.items()
    ]
    out.sort(key=lambda p: p.provider)
    return out


# CloudResourceRef.kind → SecretsBackend value.
_KIND_TO_SECRETS_BACKEND: dict[str, SecretsBackend] = {
    "secrets_manager_secret":  SecretsBackend.AWS_SECRETS_MANAGER,
    "ssm_parameter":           SecretsBackend.AWS_SSM,
    "key_vault_secret":        SecretsBackend.AZURE_KEY_VAULT,
    "secret_manager_secret":   SecretsBackend.GCP_SECRET_MANAGER,
}


def derive_secrets_backend(
    cloud_resources: list[CloudResourceRef],
    integration_hits: list[IntegrationHit],
) -> SecretsBackend:
    """Synthesise the platform-wide secrets backend.

    Counts evidence per candidate backend (each CloudResourceRef adds 1,
    each Vault hit adds 1), then picks the backend with the most
    references.  Ties resolve alphabetically by enum value for
    reproducibility.  No evidence → SecretsBackend.NONE.
    """
    counts: Counter[SecretsBackend] = Counter()
    for r in cloud_resources or []:
        backend = _KIND_TO_SECRETS_BACKEND.get(r.kind)
        if backend:
            counts[backend] += max(1, len(r.references))
    for h in integration_hits:
        if h.bucket == "vault":
            counts[SecretsBackend.HASHICORP_VAULT] += 1
    if not counts:
        return SecretsBackend.NONE
    # Pick highest count; tie-break by alphabetical enum value for
    # determinism across runs.
    top = max(counts.items(), key=lambda kv: (kv[1], -ord(kv[0].value[0])))
    return top[0]


# ── File-path → service helper (shared with other resolvers' pattern) ───────

def make_file_to_service(services: list[ServiceInfo]) -> Callable[[IntegrationHit], str]:
    norm: list[tuple[str, str]] = []
    fallback = ""
    for s in services:
        path = (s.path or "").replace("\\", "/").strip("/")
        if not path or path == ".":
            fallback = fallback or s.name
            continue
        norm.append((path + "/", s.name))
    norm.sort(key=lambda t: len(t[0]), reverse=True)

    def _resolve(hit: IntegrationHit) -> str:
        fp = hit.file.replace("\\", "/").lstrip("/")
        for prefix, name in norm:
            if fp.startswith(prefix):
                return name
        return fallback

    return _resolve
