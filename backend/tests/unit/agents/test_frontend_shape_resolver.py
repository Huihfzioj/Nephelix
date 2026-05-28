"""Unit tests for Phase 2 / Track B — Frontend Shape Resolver."""
from backend.orchestrator.agents.code_intelligence.frontend_shape_resolver import (
    resolve, needs_config_file, FrontendShape, CONFIG_FILES_BY_FRAMEWORK,
)
from backend.shared.schemas.pipeline_state import ServiceInfo, ServiceKind


def _svc(deps: dict, lang: str = "JavaScript") -> ServiceInfo:
    return ServiceInfo(
        name="web", path="apps/web", language=lang, dependencies=deps,
    )


# ── Non-frontend services are left alone ────────────────────────────────────

def test_non_js_service_is_ignored():
    s = ServiceInfo(name="api", path="apps/api", language="Python")
    out = resolve(s)
    assert out.kind is None
    assert "lang!=js/ts" in out.reasons


def test_js_service_with_no_framework_is_ignored():
    # Likely an Express/Fastify API — leave alone, ServiceKind.SERVICE stays.
    out = resolve(_svc({"express": "^4"}))
    assert out.kind is None


# ── framework-name fallback (regression for ProjetTest run) ──────────────────

def test_framework_name_react_fallback_when_no_dep_matches():
    """Upstream detector tagged service.framework='React' but the deps map
    didn't expose `react-scripts` / `vite` (e.g. they were in
    devDependencies and an older parser dropped them).  Resolver should
    still flag the service as STATIC_SITE."""
    svc = ServiceInfo(name="web", path="apps/web", language="JavaScript",
                      framework="React", dependencies={"react": "^18"})
    out = resolve(svc)
    assert out.kind == ServiceKind.STATIC_SITE
    assert "framework-name fallback" in " ".join(out.reasons)


def test_framework_name_vue_fallback():
    svc = ServiceInfo(name="web", path="apps/web", language="TypeScript",
                      framework="Vue", dependencies={})
    out = resolve(svc)
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.framework_hint == "vue"


def test_framework_name_fallback_skipped_for_unknown_framework():
    svc = ServiceInfo(name="api", path="apps/api", language="JavaScript",
                      framework="Express", dependencies={})
    out = resolve(svc)
    assert out.kind is None    # Express is a backend; left alone


# ── Next.js: needs the config to disambiguate ───────────────────────────────

def test_next_with_output_export_is_static():
    out = resolve(_svc({"next": "^14"}),
                  next_config_text="module.exports = { output: 'export' }")
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.build_output_dir == "out"
    assert any("output='export'" in r for r in out.reasons)


def test_next_with_output_standalone_is_ssr():
    out = resolve(_svc({"next": "^14"}),
                  next_config_text="export default { output: 'standalone' }")
    assert out.kind == ServiceKind.SSR_APP
    assert out.build_output_dir == ".next/standalone"


def test_next_with_no_config_defaults_to_ssr():
    out = resolve(_svc({"next": "^14"}), next_config_text="")
    assert out.kind == ServiceKind.SSR_APP
    assert "default = SSR" in " ".join(out.reasons)


def test_next_with_unrelated_config_defaults_to_ssr():
    out = resolve(_svc({"next": "^14"}),
                  next_config_text="module.exports = { reactStrictMode: true }")
    assert out.kind == ServiceKind.SSR_APP


# ── Vite / CRA / Gatsby / Angular — unambiguous static ──────────────────────

def test_vite_is_static():
    out = resolve(_svc({"vite": "^5", "react": "^18"}))
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.build_output_dir == "dist"
    assert out.framework_hint == "vite"


def test_cra_is_static():
    out = resolve(_svc({"react-scripts": "5.0.1"}))
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.build_output_dir == "build"


def test_gatsby_is_static():
    out = resolve(_svc({"gatsby": "^5"}))
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.build_output_dir == "public"


def test_angular_is_static():
    out = resolve(_svc({"@angular/core": "^17", "@angular/cli": "^17"}))
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.framework_hint == "angular"


# ── Remix — unambiguous SSR ─────────────────────────────────────────────────

def test_remix_is_ssr():
    out = resolve(_svc({"@remix-run/dev": "^2", "@remix-run/serve": "^2"}))
    assert out.kind == ServiceKind.SSR_APP


# ── Nuxt: disambiguated by ssr flag ─────────────────────────────────────────

def test_nuxt_with_ssr_false_is_static():
    out = resolve(_svc({"nuxt": "^3"}),
                  nuxt_config_text="export default { ssr: false }")
    assert out.kind == ServiceKind.STATIC_SITE


def test_nuxt_default_is_ssr():
    out = resolve(_svc({"nuxt": "^3"}), nuxt_config_text="")
    assert out.kind == ServiceKind.SSR_APP


def test_nuxt_with_ssr_true_is_ssr():
    out = resolve(_svc({"nuxt": "^3"}),
                  nuxt_config_text="export default { ssr: true }")
    assert out.kind == ServiceKind.SSR_APP


# ── Astro: disambiguated by output mode ─────────────────────────────────────

def test_astro_default_is_static():
    out = resolve(_svc({"astro": "^4"}))
    assert out.kind == ServiceKind.STATIC_SITE
    assert out.build_output_dir == "dist"


def test_astro_with_output_server_is_ssr():
    out = resolve(_svc({"astro": "^4"}),
                  astro_config_text="export default defineConfig({ output: 'server' })")
    assert out.kind == ServiceKind.SSR_APP


def test_astro_with_output_hybrid_is_ssr():
    out = resolve(_svc({"astro": "^4"}),
                  astro_config_text="output: 'hybrid'")
    assert out.kind == ServiceKind.SSR_APP


# ── SvelteKit: disambiguated by adapter ─────────────────────────────────────

def test_sveltekit_with_adapter_static_is_static():
    out = resolve(_svc({"@sveltejs/kit": "^2"}),
                  svelte_config_text="import adapter from '@sveltejs/adapter-static';")
    assert out.kind == ServiceKind.STATIC_SITE


def test_sveltekit_with_adapter_node_is_ssr():
    out = resolve(_svc({"@sveltejs/kit": "^2"}),
                  svelte_config_text="import adapter from '@sveltejs/adapter-node';")
    assert out.kind == ServiceKind.SSR_APP


def test_sveltekit_with_no_adapter_defaults_to_ssr():
    out = resolve(_svc({"@sveltejs/kit": "^2"}))
    assert out.kind == ServiceKind.SSR_APP


# ── needs_config_file helper ────────────────────────────────────────────────

def test_needs_config_file_for_disambiguating_frameworks():
    assert needs_config_file(_svc({"next": "^14"})) == "next"
    assert needs_config_file(_svc({"nuxt": "^3"})) == "nuxt"
    assert needs_config_file(_svc({"astro": "^4"})) == "astro"
    assert needs_config_file(_svc({"@sveltejs/kit": "^2"})) == "svelte"


def test_needs_config_file_returns_empty_for_unambiguous_frameworks():
    assert needs_config_file(_svc({"vite": "^5"})) == ""
    assert needs_config_file(_svc({"react-scripts": "5.0.1"})) == ""
    assert needs_config_file(_svc({"gatsby": "^5"})) == ""


def test_needs_config_file_returns_empty_for_non_frontend():
    assert needs_config_file(ServiceInfo(name="api", path=".", language="Python")) == ""
    assert needs_config_file(_svc({"express": "^4"})) == ""


def test_config_files_by_framework_covers_every_disambiguating_label():
    # Maintenance guard: every framework `needs_config_file` can return
    # must have a CONFIG_FILES_BY_FRAMEWORK entry, else the agent has no
    # idea which file to fetch.
    disambiguating = {"next", "nuxt", "astro", "svelte"}
    assert disambiguating == set(CONFIG_FILES_BY_FRAMEWORK)
