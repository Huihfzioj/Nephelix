"""Unit tests for Phase 2 / Track I — Domain Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.domain_resolver import (
    DomainHit, scan_text, scan_grep_lines, resolve, make_file_to_service,
    build_grep_megapattern, _is_public_host, _host_from_url,
)
from backend.shared.schemas.pipeline_state import ServiceInfo


# ── _is_public_host ─────────────────────────────────────────────────────────

def test_is_public_host_accepts_real_domain():
    assert _is_public_host("api.example-customer.com") is True
    assert _is_public_host("app.acme.io") is True


def test_is_public_host_rejects_localhost():
    assert _is_public_host("localhost") is False
    assert _is_public_host("127.0.0.1") is False


def test_is_public_host_rejects_private_ips():
    assert _is_public_host("10.0.0.5") is False
    assert _is_public_host("192.168.1.1") is False
    assert _is_public_host("172.20.0.5") is False


def test_is_public_host_rejects_internal_zones():
    assert _is_public_host("api.local") is False
    assert _is_public_host("svc.internal") is False
    assert _is_public_host("api.svc.cluster.local") is False


def test_is_public_host_rejects_placeholders():
    assert _is_public_host("example.com") is False
    assert _is_public_host("your-domain.com") is False


def test_is_public_host_rejects_wildcards():
    assert _is_public_host("*.example.com") is False
    assert _is_public_host("?.api") is False


def test_is_public_host_rejects_single_label():
    assert _is_public_host("api") is False
    assert _is_public_host("frontend") is False


def test_is_public_host_rejects_empty():
    assert _is_public_host("") is False


# ── _host_from_url ──────────────────────────────────────────────────────────

def test_host_from_url_https_default_tls():
    host, tls = _host_from_url("https://api.acme.io/v1")
    assert host == "api.acme.io"
    assert tls is True


def test_host_from_url_http_no_tls():
    host, tls = _host_from_url("http://api.acme.io/v1")
    assert host == "api.acme.io"
    assert tls is False


def test_host_from_url_scheme_less_assumes_tls():
    host, tls = _host_from_url("api.acme.io/v1")
    assert host == "api.acme.io"
    assert tls is True


def test_host_from_url_strips_port():
    host, _ = _host_from_url("https://api.acme.io:8443/v1")
    assert host == "api.acme.io"


# ── CORS detection ──────────────────────────────────────────────────────────

def test_scan_text_fastapi_allow_origins():
    hits = scan_text(
        "app.add_middleware(CORSMiddleware, allow_origins=['https://app.acme.io'])",
        "main.py",
    )
    assert any(h.source == "cors" and h.host == "app.acme.io" for h in hits)


def test_scan_text_express_cors_origin_array():
    hits = scan_text(
        "app.use(cors({ origin: ['https://app.acme.io', 'https://admin.acme.io'] }));",
        "server.ts",
    )
    hosts = {h.host for h in hits if h.source == "cors"}
    assert hosts == {"app.acme.io", "admin.acme.io"}


def test_scan_text_spring_cross_origin():
    hits = scan_text(
        '@CrossOrigin(origins = "https://app.acme.io")',
        "Controller.java",
    )
    assert any(h.source == "cors" and h.host == "app.acme.io" for h in hits)


def test_scan_text_django_cors_allowed_origins():
    hits = scan_text(
        "CORS_ALLOWED_ORIGINS = ['https://app.acme.io', 'https://admin.acme.io']",
        "settings.py",
    )
    hosts = {h.host for h in hits if h.source == "cors"}
    assert hosts == {"app.acme.io", "admin.acme.io"}


def test_scan_text_cors_env_var():
    hits = scan_text("CORS_ORIGINS=https://app.acme.io", ".env")
    assert any(h.source == "cors" and h.host == "app.acme.io" for h in hits)


# ── OAuth redirect URIs ─────────────────────────────────────────────────────

def test_scan_text_oauth_redirect_uri_python():
    hits = scan_text(
        "redirect_uri='https://app.acme.io/auth/callback'",
        "oauth.py",
    )
    assert any(h.source == "oauth_redirect" and h.host == "app.acme.io" for h in hits)


def test_scan_text_oauth_redirect_uri_js():
    hits = scan_text(
        "{ redirectUri: 'https://app.acme.io/callback' }",
        "auth.ts",
    )
    assert any(h.source == "oauth_redirect" and h.host == "app.acme.io" for h in hits)


def test_scan_text_oauth_callback_url_camel():
    hits = scan_text(
        "callbackURL: 'https://api.acme.io/auth/google/callback'",
        "auth.ts",
    )
    assert any(h.source == "oauth_redirect" and h.host == "api.acme.io" for h in hits)


def test_scan_text_auth0_callback_url_env():
    hits = scan_text(
        "AUTH0_CALLBACK_URL=https://app.acme.io/callback", ".env",
    )
    assert any(h.source == "oauth_redirect" and h.host == "app.acme.io" for h in hits)


# ── Webhook targets ─────────────────────────────────────────────────────────

def test_scan_text_webhook_url_js():
    hits = scan_text(
        "{ webhook_url: 'https://api.acme.io/webhooks/order' }", "config.ts",
    )
    assert any(h.source == "webhook" and h.host == "api.acme.io" for h in hits)


def test_scan_text_webhook_env_var():
    hits = scan_text("WEBHOOK_URL=https://api.acme.io/incoming", ".env")
    assert any(h.source == "webhook" and h.host == "api.acme.io" for h in hits)


def test_scan_text_stripe_webhook_url():
    hits = scan_text("STRIPE_WEBHOOK_URL=https://api.acme.io/webhooks/stripe", ".env")
    assert any(h.source == "stripe_webhook" and h.host == "api.acme.io" for h in hits)


# ── Public-URL env vars ─────────────────────────────────────────────────────

def test_scan_text_public_url_env():
    hits = scan_text("PUBLIC_URL=https://app.acme.io", ".env")
    assert any(h.source == "env_url" and h.host == "app.acme.io" for h in hits)


def test_scan_text_api_url_env():
    hits = scan_text("API_URL=https://api.acme.io", ".env.production")
    assert any(h.source == "env_url" and h.host == "api.acme.io" for h in hits)


def test_scan_text_next_public_api_url():
    hits = scan_text("NEXT_PUBLIC_API_URL=https://api.acme.io", ".env.local")
    assert any(h.source == "env_url" and h.host == "api.acme.io" for h in hits)


def test_scan_text_vite_app_url():
    hits = scan_text("VITE_APP_URL=https://app.acme.io", ".env")
    assert any(h.source == "env_url" and h.host == "app.acme.io" for h in hits)


# ── Filtering: private/placeholder hosts are dropped ────────────────────────

def test_scan_text_drops_localhost():
    hits = scan_text("API_URL=http://localhost:3000", ".env")
    assert hits == []


def test_scan_text_drops_example_com():
    hits = scan_text(
        "allow_origins=['https://example.com', 'https://app.acme.io']",
        "main.py",
    )
    hosts = {h.host for h in hits}
    assert "example.com" not in hosts
    assert "app.acme.io" in hosts


def test_scan_text_drops_private_ips():
    hits = scan_text(
        "redirect_uri='https://192.168.1.10/cb'", "oauth.py",
    )
    assert hits == []


def test_scan_text_drops_internal_dns():
    hits = scan_text(
        "callbackURL: 'https://api.svc.cluster.local/cb'", "auth.ts",
    )
    assert hits == []


# ── Comment skipping ────────────────────────────────────────────────────────

def test_scan_text_skips_comments():
    hits = scan_text("# allow_origins=['https://app.acme.io']", "main.py")
    assert hits == []


# ── scan_grep_lines ─────────────────────────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno():
    grep = [
        "services/api/main.py:42:    allow_origins=['https://app.acme.io']",
        "services/api/.env:7:STRIPE_WEBHOOK_URL=https://api.acme.io/wh/stripe",
        "junk no colon",
        "services/api/main.py:NOT_INT:noise",
    ]
    hits = scan_grep_lines(grep)
    sources = {h.source for h in hits}
    assert {"cors", "stripe_webhook"} <= sources


# ── resolve() ────────────────────────────────────────────────────────────────

def _h(host: str, source: str = "cors", file: str = "m.py",
       needs_tls: bool = True) -> DomainHit:
    return DomainHit(host=host, source=source, file=file, line=1,
                      sdk_label="x", needs_tls=needs_tls)


def test_resolve_one_entry_per_host():
    hits = [
        _h("app.acme.io", source="cors"),
        _h("app.acme.io", source="env_url"),
        _h("api.acme.io", source="cors"),
    ]
    out = resolve(hits)
    by_host = {d.host: d for d in out}
    assert set(by_host) == {"app.acme.io", "api.acme.io"}
    assert by_host["app.acme.io"].sources == ["cors", "env_url"]


def test_resolve_needs_tls_true_when_any_hit_required_tls():
    hits = [
        _h("api.acme.io", needs_tls=False),
        _h("api.acme.io", needs_tls=True),
    ]
    out = resolve(hits)
    assert out[0].needs_tls is True


def test_resolve_needs_tls_false_only_when_all_http():
    hits = [
        _h("api.acme.io", needs_tls=False),
        _h("api.acme.io", needs_tls=False),
    ]
    out = resolve(hits)
    assert out[0].needs_tls is False


def test_resolve_drops_private_hosts_defensively():
    # Even if a DomainHit slips through with localhost, resolve drops it.
    hits = [_h("localhost"), _h("app.acme.io")]
    out = resolve(hits)
    assert [d.host for d in out] == ["app.acme.io"]


def test_resolve_alphabetical_order():
    hits = [_h("z.acme.io"), _h("a.acme.io"), _h("m.acme.io")]
    out = resolve(hits)
    assert [d.host for d in out] == sorted(d.host for d in out)


# ── make_file_to_service ────────────────────────────────────────────────────

def test_make_file_to_service_longest_prefix_wins():
    services = [
        ServiceInfo(name="api", path="services/api", language="Python"),
        ServiceInfo(name="web", path="services/web", language="TypeScript"),
    ]
    f2s = make_file_to_service(services)
    h = DomainHit(host="api.acme.io", source="cors",
                  file="services/api/main.py", line=1, sdk_label="x")
    assert f2s(h) == "api"


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_matches_known_signals():
    pat = re.compile(build_grep_megapattern())
    assert pat.search("allow_origins=['https://app.acme.io']")
    assert pat.search("redirect_uri='https://app/cb'")
    assert pat.search("WEBHOOK_URL=https://api.acme.io/x")
    assert pat.search("API_URL=https://api.acme.io")
    assert pat.search("NEXT_PUBLIC_API_URL=https://api.acme.io")
    assert not pat.search("def add(a, b): return a + b")
