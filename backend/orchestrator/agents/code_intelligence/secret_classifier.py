"""Phase 5 — secret / config / review env-var classifier.

The pipeline knows which env vars exist and whether they're
required/optional, but the K8s synthesizer needs to know which become a
`Secret` and which a `ConfigMap`, and Terraform needs to know which to
push into Secrets-Manager / Key-Vault.  Dumping everything into one or
the other is wrong: secrets in a ConfigMap leak; config in a Secret is
churn-heavy and opaque.

Classification is name-driven (the dominant, reliable signal) with a
value-based tiebreaker:

  secret  — name matches a sensitive token (PASSWORD, SECRET, TOKEN,
            API_KEY, PRIVATE_KEY, *_DSN, DATABASE_URL with embedded
            creds, …).  Fail-safe: checked FIRST.
  config  — name matches a clearly-benign token (URL/HOST/PORT/LEVEL/
            REGION/TIMEOUT/…)  OR has a concrete non-empty default.
  review  — neither pattern matched and we have no strong value signal.
            The synthesizer must default `review` → Secret (fail safe)
            and surface it for operator confirmation.

Precedence: SECRET patterns > CONFIG patterns > value heuristic > review.
"""

from __future__ import annotations

import re

# ── SECRET name patterns (checked first; fail-safe) ───────────────────────
# Substring match on the UPPER-cased name unless the pattern is a regex.
_SECRET_TOKENS = (
    "PASSWORD", "PASSWD", "PWD",
    "SECRET", "SECRETKEY",
    "TOKEN",                       # ACCESS_TOKEN, REFRESH_TOKEN, API_TOKEN…
    "APIKEY", "API_KEY", "APP_KEY", "APPKEY",
    "ACCESS_KEY", "SECRET_KEY", "PRIVATE_KEY", "PRIVATEKEY",
    "CLIENT_SECRET", "CLIENTSECRET",
    "CREDENTIAL", "CREDS", "CRED_",
    "AUTH_TOKEN", "BEARER", "OAUTH",
    "SALT", "CIPHER", "ENCRYPT", "DECRYPT", "SIGNING_KEY", "SIGNKEY",
    "JWT_SECRET", "JWT_KEY", "SESSION_SECRET", "COOKIE_SECRET",
    "WEBHOOK_SECRET", "HMAC", "SSH_KEY", "SSL_KEY", "TLS_KEY",
    "GPG", "PGP", "KEYSTORE", "TRUSTSTORE",
    "DSN",                         # SENTRY_DSN, *_DSN often embed creds
    "CONNECTION_STRING", "CONNECTIONSTRING", "CONN_STR",
    "_PEM", "PEM_", "P12", "PKCS",
    "ROOT_PASSWORD", "ADMIN_PASSWORD",
)

# Connection-URL names that almost always embed a password.
_SECRET_URL_RE = re.compile(
    r"(?:DATABASE|DB|POSTGRES|POSTGRESQL|MYSQL|MARIADB|MONGO|MONGODB|"
    r"REDIS|AMQP|RABBITMQ|CELERY|BROKER|CACHE|SQLALCHEMY)_?"
    r"(?:URL|URI|CONNECTION|CONN|DSN)$"
)

# Names that LOOK secret-ish but are NOT (public material / config).
_SECRET_FALSE_POSITIVES = (
    "PUBLIC_KEY", "PUBLICKEY", "PUBKEY",
    "TOKEN_URL", "TOKEN_ENDPOINT", "TOKEN_EXPIRE", "TOKEN_TTL",
    "TOKEN_EXPIRY", "TOKEN_LIFETIME", "TOKEN_HEADER", "TOKEN_PREFIX",
    "KEY_PATH", "KEY_FILE", "KEYFILE", "KEY_ID", "KEY_NAME", "KEY_ALIAS",
    "SECRET_NAME", "SECRET_ARN", "SECRET_ID", "SECRET_PATH",
    "SECRET_VERSION", "SECRET_REF",          # references, not the value
    "AUTH_URL", "AUTH_ENDPOINT", "AUTH_DOMAIN", "AUTH_ENABLED",
    "AUTH_HEADER", "AUTH_TYPE", "AUTH_REQUIRED",
    "CRED_PATH", "CREDENTIALS_FILE", "CREDENTIALS_PATH",
    "GOOGLE_APPLICATION_CREDENTIALS",         # a file PATH, not the secret
)

# ── CONFIG name patterns (checked after secret) ───────────────────────────
_CONFIG_TOKENS = (
    "_URL", "_URI", "_HOST", "_PORT", "_ENDPOINT", "_ADDR", "_ADDRESS",
    "_TIMEOUT", "_RETRY", "_RETRIES", "_BACKOFF", "_INTERVAL",
    "_LEVEL", "LOG_", "DEBUG", "VERBOSE",
    "ENVIRONMENT", "_ENV", "ENV_", "STAGE", "TIER",
    "REGION", "ZONE", "_AZ", "LOCALE", "_LANG", "_TZ", "TIMEZONE",
    "_SERVER", "SERVER_",          # DB/SMTP *server* = hostname → config
    "_NAME", "_NAMESPACE", "_PREFIX", "_SUFFIX", "_PATH", "_DIR",
    "_MODE", "_FLAG", "ENABLE", "DISABLE", "FEATURE_", "TOGGLE",
    "_MAX", "_MIN", "_LIMIT", "_SIZE", "_COUNT", "_POOL", "WORKERS",
    "REPLICAS", "CONCURRENCY", "BATCH", "PAGE_SIZE",
    "_VERSION", "BUILD_", "COMMIT", "RELEASE",
    "CORS_", "ALLOWED_", "ORIGINS", "TRUSTED_",
    # API base-path / version-prefix routing constants (e.g. FastAPI
    # `API_V1_STR=/api/v1`, Spring `server.servlet.context-path`).  These
    # are routing config, never secret.  `_STR` is a conventional string-
    # literal-config suffix; secret tokens are matched FIRST so a name
    # like CONN_STR / *_SECRET_STR still classifies as secret.
    "API_V1", "API_V2", "API_VERSION", "CONTEXT_PATH", "ROUTE_PREFIX",
    "_STR",
    "PROJECT", "APP_NAME", "SERVICE_NAME", "CLUSTER",
    "BUCKET",            # the bucket NAME is config; creds are separate vars
    "_ARN", "_ID",       # resource identifiers, not credentials
)


def classify_env_var(
    name: str,
    *,
    required: bool = False,
    default_value: str | None = None,
) -> str:
    """Return 'secret' | 'config' | 'review' for one env-var name.

    `default_value`: the example/default seen for this var (from .env or
    Spring `${VAR:default}`).  None = unknown; "" = explicitly blank.
    """
    if not name:
        return "review"
    up = name.upper()

    # 1. Explicit non-secret look-alikes win over the broad secret tokens
    #    (e.g. PUBLIC_KEY, SECRET_NAME, AUTH_URL, TOKEN_EXPIRE).
    if any(fp in up for fp in _SECRET_FALSE_POSITIVES):
        # Fall through to config/value logic — skip the secret check.
        pass
    else:
        if _SECRET_URL_RE.search(up):
            return "secret"
        if any(tok in up for tok in _SECRET_TOKENS):
            return "secret"

    # 2. Clearly-benign config names
    if any(tok in up for tok in _CONFIG_TOKENS):
        return "config"

    # 3. Value heuristic tiebreaker
    if default_value is not None:
        if default_value == "":
            # Blank placeholder on a required var → almost always a secret
            # the operator must fill in.
            if required:
                return "secret"
            return "review"
        # A concrete, non-empty default is published in the repo → by
        # definition not a secret.
        return "config"

    # 4. No name or value signal at all → `review`.  We deliberately do
    #    NOT short-circuit required-vars to "secret" here: that would hide
    #    them from the review bucket the operator is meant to inspect.
    #    The fail-safe (review → Secret) is the SYNTHESIZER's job and is
    #    documented on ArchitectureReport.review_env_vars.  `required` is
    #    too weak a signal on its own (DB host/user are required but not
    #    secret).
    return "review"


def classify_env_vars(
    required: set[str] | list[str],
    optional: set[str] | list[str],
    defaults: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Bucket every env var.  Each name lands in exactly one list.

    `defaults`: {name: example_or_default_value} aggregated from .env /
    Spring placeholders (value "" means explicitly blank).
    """
    defaults = defaults or {}
    req = set(required or [])
    opt = set(optional or [])
    out: dict[str, list[str]] = {"secret": [], "config": [], "review": []}
    seen: set[str] = set()
    # Required first so a name appearing in both buckets is treated as
    # required (the stronger signal).
    for name in sorted(req) + sorted(opt - req):
        if name in seen:
            continue
        seen.add(name)
        bucket = classify_env_var(
            name,
            required=name in req,
            default_value=defaults.get(name),
        )
        out[bucket].append(name)
    return out
