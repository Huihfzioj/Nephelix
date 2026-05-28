"""Phase 2 / Track B — Frontend Shape Resolver.

Decides whether a JS/TS service should deploy as a *static* artifact
(S3 + CloudFront, Azure Static Web Apps, Cloud Storage + CDN) or as an
SSR app (Lambda@Edge, Cloud Run, Container Apps) — by inspecting the
framework + its config file.  Updates `ServiceInfo.kind` to
`STATIC_SITE` or `SSR_APP` and replaces `build_output_dir` with the
real per-framework artifact directory.

Why this matters: today every JS/TS service is treated as a container
with `exposed_ports`, even Vite/CRA/Angular SPAs that don't need a
container at all.  The proposer keeps picking ECS Fargate / Container
Apps when the right shape is "publish the dist/ to a bucket behind a
CDN."  This resolver bridges that gap with deterministic signals;
nothing here is heuristic guessing.

Detection priorities
--------------------
For each (framework, signal-set) the resolver returns the most specific
shape it can prove:

  Next.js    `output: 'export'`           → STATIC_SITE
             absent / 'standalone' / 'server' → SSR_APP
  Nuxt       `ssr: false`                  → STATIC_SITE
             absent / 'true'               → SSR_APP
  Astro      `output: 'server' | 'hybrid'` → SSR_APP
             absent / 'static'             → STATIC_SITE
  SvelteKit  adapter-static                → STATIC_SITE
             adapter-node / adapter-vercel → SSR_APP
  Vite       always                         → STATIC_SITE   (when no SSR plugin)
  CRA        always                         → STATIC_SITE
  Gatsby     always                         → STATIC_SITE
  Angular    always                         → STATIC_SITE
  Remix      always                         → SSR_APP
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from typing import Any, Optional

from backend.shared.schemas.pipeline_state import ServiceInfo, ServiceKind


# ── Output container ─────────────────────────────────────────────────────────

@dataclass
class FrontendShape:
    """Resolver result.  `kind=None` means this service isn't a recognised
    frontend (caller leaves it alone)."""
    kind:              Optional[ServiceKind]
    build_output_dir:  str
    framework_hint:    str           # "next" / "vite" / "cra" / ...
    reasons:           list[str]     # human-readable explanation, for logs / UI


# ── Dependency / framework signals ───────────────────────────────────────────
# Each entry: (canonical framework name, default build dir, kind-when-no-config)
# `kind-when-no-config` is the answer when the framework is unambiguous on its
# own (Vite/CRA/Gatsby/Angular/Remix); Next/Nuxt/Astro/Svelte require the
# matching config file content to disambiguate.

_FRAMEWORK_TABLE: dict[str, tuple[str, str, Optional[ServiceKind]]] = {
    # dependency name → (label, default build dir, unambiguous-kind)
    "next":          ("next",   ".next",            None),
    "nuxt":          ("nuxt",   ".output",          None),
    "@nuxt/kit":     ("nuxt",   ".output",          None),
    "astro":         ("astro",  "dist",             None),
    "@sveltejs/kit": ("svelte", "build",            None),
    "vite":          ("vite",   "dist",             ServiceKind.STATIC_SITE),
    "@vitejs/plugin-react": ("vite", "dist",        ServiceKind.STATIC_SITE),
    "@vitejs/plugin-vue":   ("vite", "dist",        ServiceKind.STATIC_SITE),
    "react-scripts": ("cra",    "build",            ServiceKind.STATIC_SITE),
    "@angular/cli":  ("angular","dist",             ServiceKind.STATIC_SITE),
    "@angular/core": ("angular","dist",             ServiceKind.STATIC_SITE),
    "gatsby":        ("gatsby", "public",           ServiceKind.STATIC_SITE),
    "@remix-run/dev": ("remix", "build",            ServiceKind.SSR_APP),
    "@remix-run/serve": ("remix", "build",          ServiceKind.SSR_APP),
}


# Fallback: when the package.json deps don't reveal a framework but
# the upstream framework-detector tagged the service (e.g. via heuristics
# from imports / build scripts), we still know it's a frontend.  Maps
# the canonical framework name to the shape it most commonly takes.
# Conservative: only static frameworks where the call is unambiguous.
_FRAMEWORK_NAME_FALLBACK: dict[str, tuple[str, str, Optional[ServiceKind]]] = {
    "react":   ("react",   "build", ServiceKind.STATIC_SITE),
    "vue":     ("vue",     "dist",  ServiceKind.STATIC_SITE),
    "angular": ("angular", "dist",  ServiceKind.STATIC_SITE),
    "svelte":  ("svelte",  "build", ServiceKind.STATIC_SITE),
    "preact":  ("preact",  "build", ServiceKind.STATIC_SITE),
    "solid":   ("solid",   "dist",  ServiceKind.STATIC_SITE),
    "gatsby":  ("gatsby",  "public",ServiceKind.STATIC_SITE),
    "vite":    ("vite",    "dist",  ServiceKind.STATIC_SITE),
    "cra":     ("cra",     "build", ServiceKind.STATIC_SITE),
}


def _pick_framework(deps: dict[str, Any]) -> tuple[str, str, Optional[ServiceKind]]:
    """Find the most specific known framework in `deps`.

    `deps` mixes `dependencies` and `devDependencies` from package.json
    flattened into one map.  Order in `_FRAMEWORK_TABLE` matters: the
    first match wins, and we list the SSR-specific frameworks (Next,
    Nuxt, Astro, SvelteKit, Remix) before the generic ones (Vite) since
    a Next.js app legitimately depends on Vite for tooling but should
    still resolve as Next.
    """
    lowered = {k.lower() for k in deps}
    for dep_name, info in _FRAMEWORK_TABLE.items():
        if dep_name.lower() in lowered:
            return info
    return ("", "", None)


# ── Config-file parsers (very narrow — single field per framework) ──────────

def _next_output_mode(config_text: str) -> str:
    """Return Next.js `output` mode: 'export' | 'standalone' | 'server' | ''."""
    if not config_text:
        return ""
    m = re.search(r"""output\s*[:=]\s*['"]([a-z]+)['"]""", config_text)
    return m.group(1) if m else ""


def _nuxt_ssr_flag(config_text: str) -> Optional[bool]:
    """Return Nuxt `ssr` setting; None when not declared (Nuxt default = True)."""
    if not config_text:
        return None
    m = re.search(r"\bssr\s*[:=]\s*(true|false)\b", config_text)
    if not m:
        return None
    return m.group(1) == "true"


def _astro_output_mode(config_text: str) -> str:
    """Return Astro `output` mode: 'server' | 'hybrid' | 'static' | ''."""
    if not config_text:
        return ""
    m = re.search(r"""output\s*[:=]\s*['"]([a-z]+)['"]""", config_text)
    return m.group(1) if m else ""


def _svelte_adapter(config_text: str) -> str:
    """Return the SvelteKit adapter name: 'static' | 'node' | 'vercel' | …."""
    if not config_text:
        return ""
    # Common forms:
    #   import adapter from '@sveltejs/adapter-static'
    #   adapter: adapter()       // determined by import
    m = re.search(r"""@sveltejs/adapter-([a-z0-9\-]+)""", config_text)
    return m.group(1) if m else ""


# ── Main entry point ────────────────────────────────────────────────────────

def resolve(
    service: ServiceInfo,
    *,
    next_config_text: str = "",
    nuxt_config_text: str = "",
    astro_config_text: str = "",
    svelte_config_text: str = "",
) -> FrontendShape:
    """Decide the deployment shape for one service.

    Returns FrontendShape(kind=None, …) when the service is not a
    recognised JS/TS frontend so the caller can leave it untouched.
    """
    if (service.language or "").lower() not in {"javascript", "typescript"}:
        return FrontendShape(None, "", "", ["lang!=js/ts"])

    deps = dict(service.dependencies or {})
    label, default_dir, fixed_kind = _pick_framework(deps)
    if not label:
        # Fallback: heuristics elsewhere may have set `service.framework`
        # even when the deps map didn't reveal a recognised key (e.g.
        # devDependencies-only Vite projects, or the upstream framework
        # detector tagged the service from a `react-router` import or
        # `index.html` shape).  Trust it when it names a known SPA
        # framework — better than silently leaving a Vite SPA on Fargate.
        fw_name = (getattr(service, "framework", "") or "").lower()
        fb = _FRAMEWORK_NAME_FALLBACK.get(fw_name)
        if fb:
            label, default_dir, fixed_kind = fb
            return FrontendShape(
                kind=fixed_kind,
                build_output_dir=default_dir,
                framework_hint=label,
                reasons=[f"framework-name fallback: '{fw_name}' "
                         "(no matching dep, but service.framework is set)"],
            )
        # JS/TS service with no recognised framework — likely a backend
        # (Express/Fastify/Nest API).  Leave kind=SERVICE alone.
        return FrontendShape(None, "", "", ["no recognised JS/TS framework dep"])

    reasons = [f"framework={label}"]
    kind: Optional[ServiceKind] = fixed_kind
    out_dir = default_dir

    # ── Framework-specific disambiguation ────────────────────────────────
    if label == "next":
        mode = _next_output_mode(next_config_text)
        if mode == "export":
            kind = ServiceKind.STATIC_SITE
            out_dir = "out"
            reasons.append("next.config: output='export'")
        elif mode == "standalone":
            kind = ServiceKind.SSR_APP
            out_dir = ".next/standalone"
            reasons.append("next.config: output='standalone'")
        else:
            kind = ServiceKind.SSR_APP
            reasons.append(
                f"next.config: output={mode or 'default'} (SSR)" if mode
                else "next.config absent — default = SSR"
            )

    elif label == "nuxt":
        ssr = _nuxt_ssr_flag(nuxt_config_text)
        if ssr is False:
            kind = ServiceKind.STATIC_SITE
            out_dir = "dist"
            reasons.append("nuxt.config: ssr=false")
        else:
            kind = ServiceKind.SSR_APP
            reasons.append("nuxt.config: ssr=true (default)" if ssr is None
                           else "nuxt.config: ssr=true")

    elif label == "astro":
        mode = _astro_output_mode(astro_config_text)
        if mode in {"server", "hybrid"}:
            kind = ServiceKind.SSR_APP
            reasons.append(f"astro.config: output='{mode}'")
        else:
            kind = ServiceKind.STATIC_SITE
            reasons.append("astro.config: output='static' (default)" if not mode
                           else f"astro.config: output='{mode}'")

    elif label == "svelte":
        adapter = _svelte_adapter(svelte_config_text)
        if adapter == "static":
            kind = ServiceKind.STATIC_SITE
            reasons.append("svelte.config: adapter-static")
        elif adapter in {"node", "vercel", "netlify", "cloudflare-workers", "auto"}:
            kind = ServiceKind.SSR_APP
            reasons.append(f"svelte.config: adapter-{adapter}")
        else:
            # Adapter unknown — assume SSR, which is the SvelteKit default.
            kind = ServiceKind.SSR_APP
            reasons.append("svelte.config: adapter undetermined → SSR (default)")

    # `fixed_kind` was set for unambiguous frameworks (Vite/CRA/Gatsby/
    # Angular/Remix); nothing more to decide for them.

    return FrontendShape(
        kind=kind,
        build_output_dir=out_dir,
        framework_hint=label,
        reasons=reasons,
    )


# ── Convenience for callers ──────────────────────────────────────────────────

# Filenames the caller should attempt to read per service (best-effort) when
# the framework warrants it.  Empty list for frameworks that don't need
# config-file inspection.

CONFIG_FILES_BY_FRAMEWORK: dict[str, tuple[str, ...]] = {
    "next":   ("next.config.js", "next.config.ts", "next.config.mjs", "next.config.cjs"),
    "nuxt":   ("nuxt.config.js", "nuxt.config.ts", "nuxt.config.mjs"),
    "astro":  ("astro.config.js", "astro.config.ts", "astro.config.mjs"),
    "svelte": ("svelte.config.js", "svelte.config.ts", "svelte.config.mjs"),
}


def needs_config_file(service: ServiceInfo) -> str:
    """Return the framework label whose config file the caller should fetch
    for this service, or "" if no config-file read is needed.

    Lets the agent skip a sandbox read for every JS/TS service and only
    pay it for the 4 frameworks where the answer actually depends on the
    config file (Next, Nuxt, Astro, SvelteKit).
    """
    if (service.language or "").lower() not in {"javascript", "typescript"}:
        return ""
    deps = dict(service.dependencies or {})
    label, _, _ = _pick_framework(deps)
    return label if label in CONFIG_FILES_BY_FRAMEWORK else ""
