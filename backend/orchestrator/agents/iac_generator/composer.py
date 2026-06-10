"""Curated composition fallback for the IaC generator.

When the LLM exhausts its attempts on a known topology, we fall back to a
hand-written recipe that wires together verified Registry modules. The
Registry exposes module *inputs* but not *wiring* (which output feeds which
input) — that's the curated bit each recipe encodes.

A recipe is a YAML file describing:
  - `match`     : which (cloud, architecture_type, external_services) it fits
  - `resources` : top-of-file `resource "TYPE" "NAME" { ... }` blocks
  - `modules`   : `module "ALIAS" { source = ... }` blocks
  - `resources_tail` : `resource` blocks rendered AFTER modules
                      (used when they reference module outputs)
  - `outputs`   : `output "NAME" { value = ... }` blocks

Input values are written as raw HCL — strings include their own quotes,
references (`module.x.y`, `var.z`) are unquoted. The renderer does
`${project}` / `${region}` / `${env}` / `${node_sku}` substitution on
every value with `string.Template`.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from string import Template
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_RECIPES_DIR = Path(__file__).parent / "recipes"

_NODE_SKU = {
    "small":  {"aws": "t3.small",   "azure": "Standard_B2s",     "gcp": "e2-small"},
    "medium": {"aws": "t3.medium",  "azure": "Standard_D4s_v3",  "gcp": "e2-medium"},
    "large":  {"aws": "t3.large",   "azure": "Standard_D8s_v3",  "gcp": "e2-standard-4"},
}


def _load_recipes() -> list[dict]:
    recipes: list[dict] = []
    if not _RECIPES_DIR.exists():
        return recipes
    for path in sorted(_RECIPES_DIR.glob("*.yaml")):
        try:
            with path.open("r", encoding="utf-8") as f:
                recipes.append(yaml.safe_load(f))
        except Exception as e:
            logger.warning("[composer] failed to load %s: %s", path.name, e)
    return recipes


def _sanitize(s: str) -> str:
    """Project-name-safe slug for use inside Terraform string literals."""
    s = re.sub(r"[^a-zA-Z0-9-]", "-", s or "app").strip("-").lower()
    return s[:24] or "app"


def select_recipe(
    cloud: str,
    architecture_type: str,
    external_service_names: list[str],
    recipe_hint: str = "",
) -> dict | None:
    """First recipe whose match block fits, or the hinted recipe by id."""
    recipes = _load_recipes()
    # 1. Honour an explicit hint from the proposer — exact id match wins.
    if recipe_hint:
        for r in recipes:
            if (r.get("id") or "") == recipe_hint:
                logger.info("[composer] using hinted recipe '%s'", recipe_hint)
                return r
        logger.warning("[composer] recipe_hint '%s' not found, falling back to match", recipe_hint)

    ext = {(n or "").lower() for n in external_service_names}
    for r in recipes:
        m = r.get("match", {})
        if (m.get("cloud") or "").lower() != cloud.lower():
            continue
        arches = m.get("architecture_type") or []
        if isinstance(arches, str):
            arches = [arches]
        if arches and architecture_type.lower() not in [a.lower() for a in arches]:
            continue
        wanted = [s.lower() for s in (m.get("external_services_any_of") or [])]
        if wanted and not any(any(w in e for w in wanted) for e in ext):
            continue
        logger.info("[composer] selected recipe '%s' for cloud=%s arch=%s",
                    r.get("id", "?"), cloud, architecture_type)
        return r
    return None


def _substitute(value: str, ctx: dict[str, str]) -> str:
    try:
        return Template(value).safe_substitute(ctx)
    except Exception:
        return value


def _render_inputs(inputs: dict[str, str], ctx: dict[str, str], indent: str = "  ") -> list[str]:
    lines: list[str] = []
    if not inputs:
        return lines
    width = max(len(k) for k in inputs)
    for k, v in inputs.items():
        rendered = _substitute(str(v), ctx)
        # Multi-line HCL values (objects, lists with newlines) re-indent
        # so the inner braces sit inside the outer block.
        if "\n" in rendered:
            inner = rendered.strip("\n")
            inner = "\n".join(indent + ln if ln.strip() else "" for ln in inner.splitlines())
            lines.append(f"{indent}{k.ljust(width)} = {inner.lstrip()}")
        else:
            lines.append(f"{indent}{k.ljust(width)} = {rendered}")
    return lines


def _render_resource(r: dict, ctx: dict[str, str]) -> str:
    typ = r["type"]
    name = r["name"]
    body = _render_inputs(r.get("inputs", {}), ctx)
    # `raw` HCL is appended verbatim (after ${} substitution) — used for nested
    # BLOCKS (e.g. `site_config { application_stack { … } }`) that the `k = v`
    # input renderer can't express.
    raw = r.get("raw")
    if raw:
        rendered = _substitute(str(raw), ctx).strip("\n")
        body.extend("  " + ln if ln.strip() else "" for ln in rendered.splitlines())
    return "\n".join([f'resource "{typ}" "{name}" {{', *body, "}"])


def _render_module(m: dict, ctx: dict[str, str]) -> str:
    alias = m["alias"]
    head = [
        f'module "{alias}" {{',
        f'  source  = "{m["source"]}"',
    ]
    if m.get("version"):
        head.append(f'  version = "{m["version"]}"')
    body = _render_inputs(m.get("inputs", {}), ctx)
    return "\n".join([*head, *body, "}"])


def render_recipe(
    recipe: dict,
    cloud: str,
    project: str,
    region: str,
    environment: str = "production",
    node_size: str = "medium",
) -> str:
    """Render the recipe to a main.tf string."""
    ctx = {
        "project":  _sanitize(project),
        "region":   region or "us-east-1",
        "env":      environment or "production",
        "node_sku": _NODE_SKU.get(node_size, _NODE_SKU["medium"]).get(cloud, ""),
    }

    sections: list[str] = [
        f"# Generated from recipe: {recipe.get('id', '?')}",
        f"# {recipe.get('description', '')}",
        "",
    ]
    for r in recipe.get("resources", []) or []:
        sections.append(_render_resource(r, ctx))
        sections.append("")
    for m in recipe.get("modules", []) or []:
        sections.append(_render_module(m, ctx))
        sections.append("")
    for r in recipe.get("resources_tail", []) or []:
        sections.append(_render_resource(r, ctx))
        sections.append("")
    for o in recipe.get("outputs", []) or []:
        body = f'  value = {_substitute(str(o["value"]), ctx)}'
        # Outputs that expose a sensitive attribute (e.g. an API key) MUST be
        # marked sensitive or `terraform plan` errors out ("Output refers to
        # sensitive values"), which breaks the OPA plan-to-json pass AND apply.
        if o.get("sensitive"):
            body += "\n  sensitive = true"
        sections.append(f'output "{o["name"]}" {{\n{body}\n}}')
        sections.append("")
    return "\n".join(sections).rstrip() + "\n"


def try_compose(
    architecture_report: Any,
    cloud: str,
    config: Any | None,
    run_id: str = "app",
    recipe_hint: str = "",
) -> str | None:
    """Convenience entry point. Returns rendered main.tf or None."""
    arch_type = getattr(architecture_report.architecture_type, "value",
                        str(getattr(architecture_report, "architecture_type", "")))
    ext_names: list[str] = []
    for e in (getattr(architecture_report, "external_services", []) or []):
        ext_names.append(getattr(e, "name", "") or "")
        ext_names.append(getattr(e, "subtype", "") or "")
        et = getattr(e, "type", None)
        ext_names.append(getattr(et, "value", str(et) if et else ""))

    recipe = select_recipe(cloud, arch_type, ext_names, recipe_hint=recipe_hint)
    if not recipe:
        return None

    region = (getattr(config, "cloud_region", "") or "").strip()
    node_size = getattr(getattr(config, "node_size", None), "value", "medium") or "medium"
    project = re.sub(r"[^a-zA-Z0-9-]", "-", str(run_id))[:20] or "app"
    return render_recipe(
        recipe, cloud=cloud, project=project,
        region=region, node_size=node_size,
    )
