"""Phase 2 / Track I — Domain / TLS / CORS Resolver.

Pulls every public hostname the application references out of the
source — CORS allowlists, OAuth redirect URIs, webhook targets,
`*_URL` env-var defaults — and turns them into
`DomainRequirement` entries on the `ArchitectureReport`.

These drive the proposer / iac_generator to:
  * Provision an ACM cert (AWS) / Key Vault cert (Azure) / GCP-managed
    cert per host.
  * Add Route 53 / Azure DNS / Cloud DNS records pointing at the
    cluster ALB / Front Door / Cloud Load Balancer.
  * Wire the matching listener rules on the ingress for `needs_tls=True`
    domains.
  * Pre-populate the CORS configuration of the API gateway / ingress.

Private / placeholder / localhost addresses are dropped — only hosts
the platform plausibly needs to own end up in the report.
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from typing import Callable, Iterable
from urllib.parse import urlparse

from backend.shared.schemas.pipeline_state import (
    DomainRequirement, ServiceInfo,
)


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class DomainHit:
    host:      str            # extracted hostname (no scheme, no port, no path)
    source:    str            # one of _ALLOWED_SOURCES
    file:      str
    line:      int
    sdk_label: str
    snippet:   str = ""
    needs_tls: bool = True    # default True; only HTTP-only URLs flip this False


_ALLOWED_SOURCES = frozenset({
    "cors", "oauth_redirect", "webhook", "env_url",
    "stripe_webhook", "hardcoded_https",
})


# ── Private / placeholder host filter ───────────────────────────────────────
# Anything matching these is *not* a real domain the platform needs to own.

_PRIVATE_HOST_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"^localhost(?::\d+)?$",                       re.IGNORECASE),
    re.compile(r"^127\.0\.0\.\d{1,3}$"),
    re.compile(r"^0\.0\.0\.0$"),
    re.compile(r"^10\.\d{1,3}\.\d{1,3}\.\d{1,3}$"),
    re.compile(r"^192\.168\.\d{1,3}\.\d{1,3}$"),
    re.compile(r"^172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}$"),
    re.compile(r"^\[?::1\]?$"),                                # IPv6 loopback
    re.compile(r".+\.local$",                                  re.IGNORECASE),
    re.compile(r".+\.internal$",                               re.IGNORECASE),
    re.compile(r".+\.svc\.cluster\.local$",                    re.IGNORECASE),
)

_PLACEHOLDER_HOSTS: frozenset[str] = frozenset({
    "example.com", "example.org", "example.net",
    "your-domain.com", "yourdomain.com", "domain.com",
    "foo.com", "bar.com", "test.com",
})


def _is_public_host(host: str) -> bool:
    """True iff `host` looks like a real domain the platform needs to own."""
    if not host:
        return False
    h = host.lower().strip()
    # Wildcards / regex chars survived from `*.example.com` style entries —
    # not actionable as DomainRequirement.host (the proposer would emit a
    # wildcard cert from elsewhere).  Drop them.
    if any(c in h for c in {"*", "?"}):
        return False
    if h in _PLACEHOLDER_HOSTS:
        return False
    for pat in _PRIVATE_HOST_PATTERNS:
        if pat.match(h):
            return False
    # Must have at least one dot to be a hostname (single-label hosts are
    # usually short-name service refs inside a docker network).
    if "." not in h:
        return False
    return True


# ── URL → host extractor ─────────────────────────────────────────────────────

def _host_from_url(url: str) -> tuple[str, bool]:
    """Return (host, needs_tls).  `needs_tls=False` only when the scheme
    is explicitly `http://`; everything else (including scheme-less hosts)
    defaults to True."""
    url = url.strip().strip("'\"")
    if not url:
        return "", True
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").lower()
    needs_tls = (parsed.scheme.lower() != "http")
    return host, needs_tls


# ── Patterns ────────────────────────────────────────────────────────────────
# Each entry: (regex, source, sdk_label, host_group_idx).
# The captured group holds EITHER a full URL or a bare hostname; the
# extractor below normalises both.

_PATTERNS: tuple[tuple[str, str, str, int], ...] = (
    # ── CORS — Spring @CrossOrigin (typically one origin per annotation) ─
    (r"""@CrossOrigin\([^\)]*origins\s*=\s*\{?\s*['"]([^'"]+)['"]""",
        "cors", "spring.CrossOrigin", 1),
    # Env vars holding CORS allowlists (single-value common case).
    (r"""CORS_(?:ALLOWED_)?ORIGINS?\s*=\s*([^\s,;]+)""",
        "cors", "env.cors_origins", 1),

    # ── OAuth redirect / callback URIs ───────────────────────────
    (r"""\bredirect_uri\s*[:=]\s*['"](https?://[^'"]+)['"]""",
        "oauth_redirect", "oauth.redirect_uri", 1),
    (r"""\bredirectUri\s*[:=]\s*['"](https?://[^'"]+)['"]""",
        "oauth_redirect", "oauth.redirectUri", 1),
    (r"""\bcallback(?:URL|_url)\s*[:=]\s*['"](https?://[^'"]+)['"]""",
        "oauth_redirect", "oauth.callback_url", 1),
    (r"""\bAUTH0_CALLBACK_URL\s*=\s*(https?://\S+)""",
        "oauth_redirect", "auth0.env.callback_url", 1),
    (r"""\bCOGNITO_REDIRECT_URI\s*=\s*(https?://\S+)""",
        "oauth_redirect", "cognito.env.redirect_uri", 1),

    # ── Webhook targets ──────────────────────────────────────────
    (r"""\bwebhook(?:_url|URL|_endpoint|Endpoint)\s*[:=]\s*['"](https?://[^'"]+)['"]""",
        "webhook", "webhook.url", 1),
    (r"""\bWEBHOOK_URL\s*=\s*(https?://\S+)""",
        "webhook", "env.webhook_url", 1),
    (r"""\bSTRIPE_WEBHOOK_URL\s*=\s*(https?://\S+)""",
        "stripe_webhook", "stripe.env.webhook_url", 1),

    # ── Public-URL env vars (BASE_URL / PUBLIC_URL / APP_URL / FRONTEND_URL / API_URL) ─
    (r"""\b(?:PUBLIC|FRONTEND|BACKEND|API|APP|BASE|SITE|HOST|CANONICAL)_URL\s*=\s*(https?://\S+)""",
        "env_url", "env.public_url", 1),
    (r"""\bNEXT_PUBLIC_(?:API|APP|SITE|BASE)_URL\s*=\s*(https?://\S+)""",
        "env_url", "next_public.env_url", 1),
    (r"""\bVITE_(?:API|APP|SITE|BASE)_URL\s*=\s*(https?://\S+)""",
        "env_url", "vite.env_url", 1),
)


# ── Mega-pattern ─────────────────────────────────────────────────────────────

_GREP_TRIGGERS: tuple[str, ...] = (
    # CORS
    r"allow_origins\s*=\s*\[",
    r"CORS_ALLOWED_ORIGINS\s*=\s*\[",
    r"\borigin\s*:\s*\[",
    r"@CrossOrigin\(",
    r"\bCORS_(?:ALLOWED_)?ORIGINS?\s*=",
    # OAuth
    r"\bredirect_uri\b", r"\bredirectUri\b",
    r"\bcallback(?:URL|_url)\b",
    r"\bAUTH0_CALLBACK_URL\b",
    r"\bCOGNITO_REDIRECT_URI\b",
    # Webhook
    r"\bwebhook(?:_url|URL|_endpoint|Endpoint)\b",
    r"\bWEBHOOK_URL\b",
    r"\bSTRIPE_WEBHOOK_URL\b",
    # Public URL env vars
    r"\b(?:PUBLIC|FRONTEND|BACKEND|API|APP|BASE|SITE|HOST|CANONICAL)_URL\s*=",
    r"\bNEXT_PUBLIC_(?:API|APP|SITE|BASE)_URL\b",
    r"\bVITE_(?:API|APP|SITE|BASE)_URL\b",
)


def build_grep_megapattern() -> str:
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED = tuple(
    (re.compile(p), source, label, g) for p, source, label, g in _PATTERNS
)


# CORS array forms — when these context regexes match, every quoted URL on
# the same line is treated as a CORS origin.  Captures all entries in a
# multi-URL allowlist (the dominant real-world case) without needing to
# parse the array contents one regex at a time.
_CORS_ARRAY_CONTEXTS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"""\ballow_origins\s*=\s*\["""),     "fastapi.allow_origins"),
    (re.compile(r"""\bCORS_ALLOWED_ORIGINS\s*=\s*\["""), "django.CORS_ALLOWED_ORIGINS"),
    (re.compile(r"""\borigin\s*:\s*\["""),            "express.cors"),
)
# Used to enumerate every quoted URL on a CORS array line.
_QUOTED_URL = re.compile(r"""['"]((?:https?://)?[A-Za-z0-9\-_.]+(?:\.[A-Za-z]{2,})[^'"]*)['"]""")


def _scan_cors_array_line(line: str) -> list[tuple[str, str]]:
    """Return [(url, sdk_label), …] for every quoted URL on a CORS-array
    context line.  Empty when the line isn't a CORS-array context."""
    label = ""
    for ctx_re, ctx_label in _CORS_ARRAY_CONTEXTS:
        if ctx_re.search(line):
            label = ctx_label
            break
    if not label:
        return []
    return [(m.group(1), label) for m in _QUOTED_URL.finditer(line)]


def scan_text(text: str, file: str) -> list[DomainHit]:
    out: list[DomainHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        # CORS-array multi-URL pass first — handles `['https://a', 'https://b']`
        # forms that single-shot regex can't reliably split.
        for url, label in _scan_cors_array_line(line):
            host, needs_tls = _host_from_url(url)
            if not _is_public_host(host):
                continue
            out.append(DomainHit(
                host=host, source="cors", file=file, line=lineno,
                sdk_label=label, snippet=line[:200], needs_tls=needs_tls,
            ))
        # Single-shot patterns for everything else.
        for regex, source, label, g in _COMPILED:
            if source not in _ALLOWED_SOURCES:
                continue
            for m in regex.finditer(line):
                try:
                    captured = m.group(g) if g else ""
                except IndexError:
                    captured = ""
                if not captured:
                    continue
                host, needs_tls = _host_from_url(captured)
                if not _is_public_host(host):
                    continue
                out.append(DomainHit(
                    host=host, source=source, file=file, line=lineno,
                    sdk_label=label, snippet=line[:200], needs_tls=needs_tls,
                ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[DomainHit]:
    out: list[DomainHit] = []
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


# ── Resolution ──────────────────────────────────────────────────────────────

def resolve(
    hits: list[DomainHit],
    hit_to_service: Callable[[DomainHit], str] | None = None,
) -> list[DomainRequirement]:
    """Aggregate hits per hostname into `DomainRequirement` entries.

    `needs_tls=True` if ANY hit for that host needed TLS — a mixed
    http/https-referenced host gets TLS because the platform must
    terminate HTTPS to serve real traffic.
    """
    by_host: dict[str, dict] = {}
    for h in hits:
        if not _is_public_host(h.host):
            continue
        entry = by_host.get(h.host)
        if entry is None:
            entry = {"sources": set(), "needs_tls": False, "files": set()}
            by_host[h.host] = entry
        entry["sources"].add(h.source)
        entry["files"].add(f"{h.file}:{h.line}")
        if h.needs_tls:
            entry["needs_tls"] = True

    out: list[DomainRequirement] = []
    for host, info in by_host.items():
        out.append(DomainRequirement(
            host=host,
            sources=sorted(info["sources"]),
            needs_tls=info["needs_tls"],
        ))
    out.sort(key=lambda d: d.host)
    return out


# ── File-path → service helper (kept for parity with other resolvers) ───────

def make_file_to_service(services: list[ServiceInfo]) -> Callable[[DomainHit], str]:
    norm: list[tuple[str, str]] = []
    fallback = ""
    for s in services:
        path = (s.path or "").replace("\\", "/").strip("/")
        if not path or path == ".":
            fallback = fallback or s.name
            continue
        norm.append((path + "/", s.name))
    norm.sort(key=lambda t: len(t[0]), reverse=True)

    def _resolve(hit: DomainHit) -> str:
        fp = hit.file.replace("\\", "/").lstrip("/")
        for prefix, name in norm:
            if fp.startswith(prefix):
                return name
        return fallback

    return _resolve
