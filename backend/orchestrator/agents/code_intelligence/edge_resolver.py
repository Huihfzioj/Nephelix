"""Resolve semgrep edge findings into structured service-to-service edges.

Phase 4 host-side processor.  Takes the raw findings emitted by
`edge_finder.py` and produces two outputs:

  * `direct_edges`     — ServiceEdge-shaped tuples (A→B) for HTTP/gRPC
  * `messaging_edges`  — pub/sub topology with producer/consumer matched
                         on topic name

Resolution strategy for each finding's `url_value` (which may be a literal
URL, a string-quoted token, an env-var reference, or a complex expression):

  1. **Literal URL** (`"http://users:3000/api"` or `"users-service:50051"`)
     → parse hostname → fuzzy-match to a known service name.
  2. **Env-var reference**
        Python:  `os.getenv("USER_SERVICE_URL")` or `os.environ["X"]`
        JS/TS:   `process.env.USER_SERVICE_URL` or `import.meta.env.X`
        Spring:  `${USER_SERVICE_URL}` (in YAML, not code)
     → extract env-var name → strip well-known suffixes (`_URL`, `_HOST`,
        `_ENDPOINT`, `_API`, `_BASE_URL`, `_SERVICE`) → fuzzy-match.
  3. **Compound / unresolved** → record as `unresolved=True` with the raw
     value so downstream tooling (or the operator) can clarify.

Service-name fuzzy matching:
  * exact match (case-insensitive)
  * normalized match (dash↔underscore, strip plural `s`)
  * prefix/contains match
  * Levenshtein-1 for short names (typo tolerance)
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


# Env-var name suffixes that mark the variable as pointing at a service URL.
# Order matters: longer prefixes first so `USER_SERVICE_BASE_URL` strips the
# longer suffix before falling back to `_URL`.
_SERVICE_URL_SUFFIXES = [
    "_BASE_URL", "_SERVICE_URL", "_SERVICE_HOST", "_SERVICE_ENDPOINT",
    "_ENDPOINT", "_BASE", "_API_URL", "_API_HOST",
    "_URL", "_HOST", "_API", "_SERVICE", "_ADDR", "_ADDRESS",
]

# Env-var prefixes that point at infrastructure, NOT internal services.
# When a referenced env-var has any of these prefixes the finding is
# discarded (the call is service→database/cache/broker, which is captured
# as an external_services entry, not a services_edge).
_INFRA_PREFIXES = (
    "DATABASE_", "DB_", "POSTGRES_", "MYSQL_", "MONGO_", "MONGODB_",
    "REDIS_", "VALKEY_", "MEMCACHED_",
    "KAFKA_", "RABBITMQ_", "RABBIT_", "NATS_", "SQS_", "SNS_",
    "S3_", "AWS_", "AZURE_", "GCP_", "GCS_",
    "SMTP_", "EMAIL_", "MAIL_",
    "SENTRY_", "DATADOG_", "NEWRELIC_", "PROMETHEUS_",
    "ELASTIC_", "OPENSEARCH_",
    "JAEGER_", "ZIPKIN_", "OTEL_",
)


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"', "`"):
        return s[1:-1]
    return s


def _looks_like_env_var_ref(value: str) -> str | None:
    """If `value` is code that references an env var, return the env-var name.

    Recognises:
        os.getenv("USER_URL")        os.environ["USER_URL"]
        process.env.USER_URL         import.meta.env.USER_URL
        getenv("USER_URL")           env::var("USER_URL")
        ${USER_URL}                  os.Getenv("USER_URL")
    """
    if not value:
        return None
    s = value.strip()

    # ${VAR} or ${VAR:default}
    m = re.match(r"^\$\{([A-Z_][A-Z0-9_]*)(?::[^}]*)?\}$", s)
    if m:
        return m.group(1)

    # Python: os.getenv("X"), os.environ["X"], os.environ.get("X")
    m = re.search(
        r"""(?:os\.getenv|os\.environ\.get|getenv)\(\s*['"]([A-Z_][A-Z0-9_]*)['"]""",
        s,
    )
    if m:
        return m.group(1)
    m = re.search(r"""os\.environ\[\s*['"]([A-Z_][A-Z0-9_]*)['"]\s*\]""", s)
    if m:
        return m.group(1)

    # JS: process.env.NAME, process.env["NAME"], import.meta.env.NAME
    m = re.search(
        r"""(?:process\.env|import\.meta\.env)\.([A-Z_][A-Z0-9_]*)""", s,
    )
    if m:
        return m.group(1)
    m = re.search(
        r"""(?:process\.env|import\.meta\.env)\[\s*['"]([A-Z_][A-Z0-9_]*)['"]\s*\]""",
        s,
    )
    if m:
        return m.group(1)

    # Go: os.Getenv("NAME")
    m = re.search(r"""os\.Getenv\(\s*"([A-Z_][A-Z0-9_]*)"\s*\)""", s)
    if m:
        return m.group(1)

    # Rust: env::var("NAME")
    m = re.search(r"""env::var\(\s*"([A-Z_][A-Z0-9_]*)"\s*\)""", s)
    if m:
        return m.group(1)

    return None


def _extract_hostname(value: str) -> str | None:
    """If `value` is a literal URL or host:port, return the hostname."""
    if not value:
        return None
    s = _strip_quotes(value)

    # Skip placeholders / fragments — we want literal host strings.
    if "${" in s or "{" in s or s.startswith("$"):
        return None

    # Full URL: scheme://host[:port][/path]
    m = re.match(r"^[a-z]+://([^/\s:]+)(?::\d+)?", s, re.IGNORECASE)
    if m:
        return m.group(1).lower()

    # Bare host:port form (common in gRPC dial targets)
    m = re.match(r"^([a-z][a-z0-9\-_.]+):\d{2,5}$", s, re.IGNORECASE)
    if m:
        return m.group(1).lower()

    return None


def _normalize_name(n: str) -> str:
    """Canonical form for fuzzy comparison: lowercase, dashes/underscores
    unified, trailing 's' tolerated, common service-y suffixes stripped."""
    if not n:
        return ""
    s = n.lower().replace("-", "_").strip(".")
    # Strip well-known service-name suffixes ("users-service" → "users")
    for suffix in ("_service", "_svc", "_api", "_app", "_server", "_backend"):
        if s.endswith(suffix) and len(s) > len(suffix) + 2:
            s = s[:-len(suffix)]
            break
    return s


def _env_var_to_service_hint(env_name: str) -> str | None:
    """Strip URL-suffix from an env-var name to get the service-name hint.

    `USER_SERVICE_URL` → `user_service` → `user` (after normalize)
    Returns None if the env var looks like infrastructure (DATABASE_*, etc.)
    """
    if not env_name:
        return None
    n = env_name.upper()
    if n.startswith(_INFRA_PREFIXES):
        return None
    for suf in _SERVICE_URL_SUFFIXES:
        if n.endswith(suf) and len(n) > len(suf):
            return n[: -len(suf)].lower()
    return None


def _match_service(candidate: str, known_services: list[str]) -> str | None:
    """Fuzzy match a candidate name against known service names.

    Order of preference: exact → normalized → contains → Levenshtein-1.
    """
    if not candidate:
        return None
    cand_low = candidate.lower()
    norm_cand = _normalize_name(candidate)

    norm_map: dict[str, str] = {_normalize_name(s): s for s in known_services}

    # 1. exact (case-insensitive)
    for s in known_services:
        if s.lower() == cand_low:
            return s

    # 2. normalized
    if norm_cand in norm_map:
        return norm_map[norm_cand]

    # 3. prefix / contains
    for s in known_services:
        if norm_cand and norm_cand in _normalize_name(s):
            return s
        if _normalize_name(s) in norm_cand and len(_normalize_name(s)) >= 3:
            return s

    # 4. Levenshtein-1 for typo tolerance (only for ≥4-char names)
    if len(norm_cand) >= 4:
        for s in known_services:
            if _edit_distance_le(norm_cand, _normalize_name(s), 1):
                return s
    return None


def _edit_distance_le(a: str, b: str, threshold: int) -> bool:
    """True iff Levenshtein(a, b) ≤ threshold.  Short-circuits beyond limit."""
    if abs(len(a) - len(b)) > threshold:
        return False
    if a == b:
        return True
    if threshold <= 0:
        return False
    # Iterative DP
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        if min(cur) > threshold:
            return False
        prev = cur
    return prev[-1] <= threshold


def _closest_match(candidate: str, known_services: list[str]) -> str | None:
    """Best fuzzy candidate even when below the confidence threshold.

    `_match_service` returns None when nothing is confident enough.  For
    the *unresolved* surface we still want to show the operator the
    nearest guess (e.g. env-var `PROFILE_API_URL` against services
    [`profiles`, `auth`] → suggest `profiles`).  Lower bar than
    `_match_service`: pure minimum edit distance on normalized names.
    """
    if not candidate or not known_services:
        return None
    norm_cand = _normalize_name(candidate)
    best = None
    best_d = 10**9
    for s in known_services:
        ns = _normalize_name(s)
        # cheap distance: prefix overlap then full Levenshtein
        d = _edit_distance(norm_cand, ns)
        if d < best_d:
            best_d = d
            best = s
    # Only suggest if it's at all plausible (distance < half the name len)
    if best and best_d <= max(2, len(_normalize_name(best)) // 2):
        return best
    return None


def _edit_distance(a: str, b: str) -> int:
    """Full Levenshtein distance (no early-exit) — for ranking candidates."""
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


# ── Public API ───────────────────────────────────────────────────────────


def resolve_edge_findings(
    raw_edge_facts: dict,
    services_by_path: dict[str, str],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Map raw semgrep findings to structured edges.

    Args:
        raw_edge_facts: output of `run_edge_extract` —
            {"services": {"<path>": {"findings": [...], ...}}}
        services_by_path: {service_path: service_name} for fuzzy matching

    Returns:
        (direct_edges, messaging_topics, unresolved)
          direct_edges:     [{from, to, protocol, lib, file, line, evidence}]
                            includes A→B inferred from matched pub/sub topics
          messaging_topics: [{topic, protocol,
                              publishers:[{service,file,line}],
                              subscribers:[{service,file,line}],
                              orphan_endpoints:[{service,file,line}]}]
          unresolved:       [{from, raw_value, protocol, file, line,
                              attempted_hostname, attempted_env_var,
                              closest_match}]
    """
    direct: list[dict] = []
    messaging: list[dict] = []
    unresolved: list[dict] = []

    known_names = sorted(set(services_by_path.values()))
    # path → name lookup (and reverse) for figuring out which service a
    # finding originated from.
    path_to_name = {p.strip("/"): n for p, n in services_by_path.items()}

    # A single svc-blob key is often "." (whole-repo scan) → its key
    # can't attribute a finding to a service.  The finding's `file`
    # (/repo/frontend/src/...) is authoritative; map it segment-anchored
    # to the owning service, longest path wins (same approach as the
    # messaging fallback's _svc_of).
    _svc_paths = sorted(
        ((p.strip("/").lower(), n) for p, n in services_by_path.items()
         if p.strip("/")),
        key=lambda x: -len(x[0]),
    )

    def _svc_of_file(fp: str, fallback):
        f = "/" + (fp or "").replace("\\", "/").strip("/").lower()
        for p, n in _svc_paths:
            if f.endswith("/" + p) or ("/" + p + "/") in f:
                return n
        return fallback

    services_block = raw_edge_facts.get("services") or {}
    for svc_path, svc_blob in services_block.items():
        if not isinstance(svc_blob, dict):
            continue
        if svc_blob.get("error"):
            continue

        # Resolve the originating service name from the path (key)
        norm_path = svc_path.strip("/") if svc_path != "." else ""
        from_service = path_to_name.get(norm_path) or path_to_name.get(svc_path)
        if not from_service and known_names:
            # Single-service fallback: if there's only one, every finding
            # belongs to it.
            from_service = known_names[0] if len(known_names) == 1 else None

        for finding in (svc_blob.get("findings") or []):
            if not isinstance(finding, dict):
                continue
            protocol = finding.get("protocol") or "unknown"
            raw_val = finding.get("url_value") or ""
            file_ = finding.get("file") or ""
            line = finding.get("line") or 0
            # Per-finding attribution beats the blob key (which is often
            # "." for a whole-repo scan and resolves to no service).
            fs = _svc_of_file(file_, from_service)

            # ── Messaging (Kafka/RabbitMQ/etc.) ────────────────────────
            if protocol in ("kafka", "rabbitmq", "nats", "sqs", "pubsub"):
                topic = _strip_quotes(raw_val).strip("[]")
                if topic:
                    messaging.append({
                        "service":   fs,
                        "topic":     topic[:200],
                        "protocol":  protocol,
                        "direction": finding.get("direction") or "any",
                        "file":      file_, "line": line,
                    })
                continue

            # ── Direct (HTTP/gRPC) ─────────────────────────────────────
            target_service = None
            resolution = None
            attempted_host = None
            attempted_env = None

            # Try env-var-name path first
            env_name = _looks_like_env_var_ref(raw_val)
            if env_name:
                attempted_env = env_name
                hint = _env_var_to_service_hint(env_name)
                if hint:
                    target_service = _match_service(hint, known_names)
                    resolution = f"env:{env_name}"

            # Fall back to literal hostname
            if target_service is None:
                host = _extract_hostname(raw_val)
                if host:
                    # 'localhost' / '127.0.0.1' indicate self-call; skip
                    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
                        continue
                    attempted_host = host
                    target_service = _match_service(host, known_names)
                    resolution = f"host:{host}"

            if target_service and target_service != fs:
                direct.append({
                    "from":     fs,
                    "to":       target_service,
                    "protocol": protocol,
                    "lib":      finding.get("lib") or "",
                    "file":     file_, "line": line,
                    "evidence": resolution or "",
                })
            elif target_service is None:
                # Best-effort closest candidate so the operator sees what we
                # *almost* matched (e.g. `PROFILE_API` → suggest `profiles`).
                _probe = (
                    _env_var_to_service_hint(attempted_env) if attempted_env
                    else attempted_host
                )
                closest = (
                    _closest_match(_probe, known_names) if _probe else None
                )
                unresolved.append({
                    "from":               fs,
                    "raw_value":          raw_val[:200],
                    "protocol":           protocol,
                    "file":               file_, "line": line,
                    "attempted_hostname": attempted_host,
                    "attempted_env_var":  attempted_env,
                    "closest_match":      closest,
                })

    # ── Aggregate messaging half-edges into topic-centric records ─────────
    # Group by (topic, protocol).  Each group has a publishers list, a
    # subscribers list, and orphans (direction=="any" or side we can't
    # classify — e.g. Go's kafka.WriterConfig which is ambiguous).
    topics: dict[tuple[str, str], dict] = {}
    for m in messaging:
        topic = m.get("topic") or ""
        proto = m.get("protocol") or ""
        if not topic:
            continue
        key = (topic, proto)
        rec = topics.setdefault(key, {
            "topic": topic, "protocol": proto,
            "publishers": [], "subscribers": [], "orphan_endpoints": [],
        })
        endpoint = {
            "service": m.get("service") or "",
            "file":    m.get("file") or "",
            "line":    m.get("line") or 0,
        }
        if not endpoint["service"]:
            continue
        direction = m.get("direction") or "any"
        if direction == "publish":
            rec["publishers"].append(endpoint)
        elif direction == "subscribe":
            rec["subscribers"].append(endpoint)
        else:
            rec["orphan_endpoints"].append(endpoint)

    messaging_topics = list(topics.values())

    # Infer direct A→B edges from matched topics: every publisher →
    # every subscriber of the same topic (cross-service only).
    inferred: list[dict] = []
    for rec in messaging_topics:
        for pub in rec["publishers"]:
            for sub in rec["subscribers"]:
                if pub["service"] and sub["service"] and pub["service"] != sub["service"]:
                    inferred.append({
                        "from":     pub["service"],
                        "to":       sub["service"],
                        "protocol": rec["protocol"],
                        "lib":      f"topic:{rec['topic']}",
                        "file":     pub["file"], "line": pub["line"],
                        "evidence": f"topic:{rec['topic']}",
                    })
    direct.extend(inferred)

    # Dedupe direct edges (same from/to/protocol can fire from many call sites)
    seen: set[tuple] = set()
    uniq_direct = []
    for e in direct:
        key = (e["from"], e["to"], e["protocol"])
        if key in seen:
            continue
        seen.add(key)
        uniq_direct.append(e)

    return uniq_direct, messaging_topics, unresolved
