"""Architecture-proposer agent.

Sits between cloud_selector and artifact_generator. Reads the
ArchitectureReport + CloudSelection + PipelineConfig and emits a frozen
DeploymentArchitecture — the concrete set of decisions the IaC step
will translate into Terraform.

Pinning these decisions upstream means:
  * the IaC generator stops *inferring* (compute platform, networking,
    SKUs) and starts *translating* — the path the curated recipes were
    built for;
  * the user gets a small, readable artifact to review before any HCL
    is authored (cheaper than reviewing 200 lines of Terraform);
  * the recipe path can be the DEFAULT (via `recipe_hint`) rather than
    a fallback.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml
from langchain.messages import HumanMessage, SystemMessage
from langchain_groq import ChatGroq

from backend.orchestrator.agents.base import BaseAgent
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator
from backend.orchestrator.agents.architecture_proposer.decisions import (
    apply_decisions,
)
from backend.shared.config import settings
from backend.shared.schemas.pipeline_state import (
    CloudProvider,
    ComputePlatform,
    DataServiceDecision,
    DeploymentArchitecture,
    PipelineState,
)

logger = logging.getLogger(__name__)


# Compute-platform options per cloud — keeps the LLM honest about what's
# actually available on the selected cloud.
_PLATFORMS_BY_CLOUD = {
    "aws":   ["eks", "ecs_fargate", "lambda", "app_service", "vm"],
    "azure": ["aks", "azure_container_apps", "azure_functions", "app_service", "vm"],
    "gcp":   ["gke", "cloud_run", "gcp_functions", "vm"],
}

_INGRESS_BY_CLOUD = {
    "aws":   ["alb", "nginx", "api_gateway", "none"],
    "azure": ["app_gateway", "nginx", "api_gateway", "none"],
    "gcp":   ["cloud_lb", "nginx", "api_gateway", "none"],
}

_OBS_BY_CLOUD = {
    "aws":   "cloudwatch",
    "azure": "azure_monitor",
    "gcp":   "gcp_ops",
}


_RECIPES_DIR = Path(__file__).parent.parent / "iac_generator" / "recipes"


def _list_recipes() -> list[dict]:
    """Surface available curated recipes so the LLM can choose one."""
    out: list[dict] = []
    if not _RECIPES_DIR.exists():
        return out
    for p in sorted(_RECIPES_DIR.glob("*.yaml")):
        try:
            r = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            out.append({
                "id":          r.get("id", p.stem),
                "description": r.get("description", ""),
                "match":       r.get("match", {}),
            })
        except Exception as e:
            logger.warning("[architecture_proposer] failed to load %s: %s", p.name, e)
    return out


def _norm_cloud(cs: Any) -> str:
    raw = str(getattr(cs, "recommended", "") or "").lower()
    if "azur" in raw:
        return "azure"
    if "gcp" in raw or "google" in raw:
        return "gcp"
    return "aws"


def _build_prompt(state: PipelineState, cloud: str) -> tuple[str, str]:
    arch = state.architecture_report
    cfg = state.config
    report_str = arch.to_prompt_str() if arch else ""

    recipes = _list_recipes()
    recipes_md = "\n".join(
        f"- `{r['id']}` — {r['description']}"
        for r in recipes
    ) or "(none available)"

    platforms = ", ".join(_PLATFORMS_BY_CLOUD.get(cloud, []))
    ingresses = ", ".join(_INGRESS_BY_CLOUD.get(cloud, []))

    _modes = getattr(arch, "data_service_modes", {}) or {}
    managed_deps, external_deps = [], []
    for e in (getattr(arch, "external_services", []) or []):
        entry = {
            "name":    e.name,
            "type":    getattr(e.type, "value", str(e.type)),
            "subtype": getattr(e, "subtype", ""),
        }
        (external_deps if _modes.get(e.name, "managed") == "external"
         else managed_deps).append(entry)

    system = (
        "You are a senior cloud architect. Given an architecture report and a "
        "selected cloud, choose the concrete deployment architecture: compute "
        "platform, networking, data services, ingress, and observability. Be "
        "conservative — prefer managed services, single-region, multi-AZ only "
        "when the config asks for HA. "
        "IMPORTANT: create a data_services entry ONLY for MANAGED dependencies. "
        "Dependencies the operator marked EXTERNAL keep their own connection — do "
        "NOT provision them, do NOT add them to data_services, and do NOT describe "
        "them as 'managed' in the rationale (call them external). "
        "Output ONLY a JSON object matching the schema below. No markdown, no prose."
    )

    schema = {
        "compute_platform":  f"one of: {platforms}",
        "networking":        "new_vpc | existing_vpc | none",
        "cidr_block":        "e.g. 10.0.0.0/16  (only when networking=new_vpc)",
        "multi_az":          "bool",
        "ingress":           f"one of: {ingresses}",
        "data_services": [
            {
                "name":   "(MUST echo a MANAGED dependency name; omit external ones)",
                "kind":   "managed | serverless | self_hosted",
                "engine": "postgres | mysql | redis | mongodb | ...",
                "sku":    "concrete instance class for the cloud",
                "ha":     "bool",
            }
        ],
        "observability":     f"e.g. {_OBS_BY_CLOUD.get(cloud, 'none')} | none",
        "recipe_hint":       "id of a recipe from the list below, or empty string",
        "rationale":         "1–2 sentence justification",
    }

    user = "\n\n".join([
        f"## Cloud (locked)\n{cloud}",
        f"## High availability requested\n{getattr(cfg, 'high_availability', False)}",
        f"## Prefer managed services\n{getattr(cfg, 'use_managed_services', True)}",
        f"## Managed dependencies (create ONE data_services entry for each)\n{json.dumps(managed_deps, indent=2)}",
        f"## External dependencies — operator keeps these; DO NOT provision, "
        f"DO NOT add to data_services, and call them 'external' (not 'managed') "
        f"in the rationale\n{json.dumps(external_deps, indent=2)}",
        f"## Available curated recipes\n{recipes_md}",
        f"## Architecture report\n{report_str}",
        f"## Output schema (JSON only)\n```json\n{json.dumps(schema, indent=2)}\n```",
    ])
    return system, user


def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        # strip fences
        text = re.sub(r"^```(?:json)?\n", "", text)
        text = re.sub(r"\n```$", "", text)
    # take the first {...} block in case the LLM appended commentary
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON object in LLM response")
    return json.loads(match.group(0))


def _coerce_platform(value: str, cloud: str) -> ComputePlatform:
    options = _PLATFORMS_BY_CLOUD.get(cloud, [])
    val = (value or "").lower().strip()
    if val in options:
        return ComputePlatform(val)
    # sensible defaults per cloud
    fallback = {"aws": "eks", "azure": "aks", "gcp": "gke"}[cloud]
    logger.warning("[architecture_proposer] platform '%s' not valid for %s, using %s",
                   value, cloud, fallback)
    return ComputePlatform(fallback)


def _build_architecture(data: dict, state: PipelineState, cloud: str) -> DeploymentArchitecture:
    cloud_enum = CloudProvider(cloud)
    platform = _coerce_platform(data.get("compute_platform", ""), cloud)

    # Reconcile data_services against the actual external_services list:
    # every external service MUST get an entry; the LLM can't omit one and
    # can't invent extras.
    declared = data.get("data_services") or []
    by_name = {(d.get("name") or "").lower(): d for d in declared if isinstance(d, dict)}
    _modes = getattr(state.architecture_report, "data_service_modes", {}) or {}
    services: list[DataServiceDecision] = []
    for e in (getattr(state.architecture_report, "external_services", []) or []):
        # Operator chose to keep this an EXTERNAL dependency → don't provision
        # a managed data service for it (credentials are wired downstream).
        if _modes.get(e.name, "managed") == "external":
            continue
        nm = e.name
        d = by_name.get((nm or "").lower(), {})
        services.append(DataServiceDecision(
            name   = nm,
            kind   = d.get("kind", "managed"),
            engine = d.get("engine", getattr(e, "subtype", "")) or
                     getattr(e.type, "value", str(e.type)),
            sku    = d.get("sku", ""),
            ha     = bool(d.get("ha", getattr(state.config, "high_availability", False))),
        ))

    return DeploymentArchitecture(
        cloud             = cloud_enum,
        compute_platform  = platform,
        networking        = data.get("networking", "new_vpc") or "new_vpc",
        cidr_block        = data.get("cidr_block", "10.0.0.0/16") or "10.0.0.0/16",
        multi_az          = bool(data.get("multi_az", getattr(state.config, "high_availability", False))),
        ingress           = data.get("ingress", "") or "",
        data_services     = services,
        observability     = data.get("observability", _OBS_BY_CLOUD.get(cloud, "")) or "",
        recipe_hint       = data.get("recipe_hint", "") or "",
        rationale         = data.get("rationale", "") or "",
    )


def _deterministic_fallback(state: PipelineState, cloud: str) -> DeploymentArchitecture:
    """When the LLM is unavailable or returns garbage — never fail the pipeline."""
    default_platform = {"aws": "eks", "azure": "aks", "gcp": "gke"}[cloud]
    _modes = getattr(state.architecture_report, "data_service_modes", {}) or {}
    services: list[DataServiceDecision] = []
    for e in (getattr(state.architecture_report, "external_services", []) or []):
        if _modes.get(e.name, "managed") == "external":
            continue
        services.append(DataServiceDecision(
            name=e.name,
            kind="managed",
            engine=getattr(e, "subtype", "") or getattr(e.type, "value", str(e.type)),
            sku="",
            ha=getattr(state.config, "high_availability", False),
        ))
    return DeploymentArchitecture(
        cloud            = CloudProvider(cloud),
        compute_platform = ComputePlatform(default_platform),
        networking       = "new_vpc",
        multi_az         = getattr(state.config, "high_availability", False),
        ingress          = _INGRESS_BY_CLOUD.get(cloud, ["none"])[0],
        data_services    = services,
        observability    = _OBS_BY_CLOUD.get(cloud, ""),
        rationale        = "deterministic fallback (LLM unavailable)",
    )


class ArchitectureProposerAgent(BaseAgent):
    name = "architecture_proposer"
    description = "Proposes a deployment architecture before IaC synthesis."
    required_state_keys = ["architecture_report", "cloud_selection"]

    def __init__(self):
        keys = [settings.GROQ_API_KEY_1, settings.GROQ_API_KEY_2, settings.GROQ_API_KEY_3]
        keys = [k for k in keys if k]
        self.groq_rotator = GroqKeyRotator(keys=keys) if keys else None

    def _build_llm(self) -> ChatGroq | None:
        if not self.groq_rotator:
            return None
        return ChatGroq(
            api_key     = self.groq_rotator.get_current_key(),
            model       = "llama-3.3-70b-versatile",
            temperature = 0.1,
        )

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        cloud = _norm_cloud(state.cloud_selection)
        proposed: DeploymentArchitecture | None = None

        llm = self._build_llm()
        if llm is not None:
            system, user = _build_prompt(state, cloud)
            try:
                resp = await asyncio.to_thread(llm.invoke, [
                    SystemMessage(content=system),
                    HumanMessage(content=user),
                ])
                data = _extract_json(resp.content or "")
                proposed = _build_architecture(data, state, cloud)
                logger.info(
                    "[architecture_proposer] proposed: %s on %s (recipe=%s)",
                    proposed.compute_platform.value, cloud,
                    proposed.recipe_hint or "<none>",
                )
            except Exception as e:
                logger.warning("[architecture_proposer] LLM proposal failed: %s — using fallback", e)

        if proposed is None:
            proposed = _deterministic_fallback(state, cloud)

        # ── Phase 3: layer deterministic decisions on top of the LLM's
        # choices.  Reads only the Phase-2 schema slots; preserves every
        # LLM-authored field (compute_platform, networking, data_services,
        # ingress, observability, recipe_hint, rationale).
        try:
            proposed = apply_decisions(proposed, state.architecture_report)
            _excluded = [n for n, p in proposed.service_platforms.items() if p == "EXCLUDE"]
            _overrides = {n: p for n, p in proposed.service_platforms.items() if p != "EXCLUDE"}
            logger.info(
                "[architecture_proposer] decisions: per_svc=%s excluded=%s "
                "sticky=%s nat=%s otlp_coll=%s apm=%s relays=%s "
                "kms=%s multi_az_enforced=%s region=%s",
                _overrides or "{}", _excluded or [],
                proposed.needs_sticky_sessions, proposed.needs_nat_gateway,
                proposed.needs_otlp_collector, proposed.needs_apm_sidecars or [],
                proposed.needs_flag_relays or [],
                proposed.enforce_kms_everywhere, proposed.enforce_multi_az,
                proposed.pinned_region or "-",
            )
        except Exception as e:
            logger.warning(
                "[architecture_proposer] decision layer failed: %s — "
                "shipping LLM proposal as-is", e,
            )

        # Auto-approve unless config requires explicit user review.
        require_approval = getattr(state.config, "require_architecture_approval", False)
        return {
            "proposed_architecture": proposed,
            "architecture_approved": not require_approval,
        }
