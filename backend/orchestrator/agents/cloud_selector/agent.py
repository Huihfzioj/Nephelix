import logging
from typing import Any, Optional

from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import (
    PipelineState, CloudSelection, CloudProvider,
)

logger = logging.getLogger(__name__)

# Cloud-SDK provider tags (as written by the cloud_sdk_resolver / Module A/B
# into CloudResourceRef.properties["provider"]) → CloudProvider.  Only the
# three real clouds map; "any" (cloud-agnostic ORMs) and external-SaaS tags
# (stripe/openai/…) carry no cloud signal and are ignored.
_PROVIDER_TO_CLOUD: dict[str, CloudProvider] = {
    "aws":   CloudProvider.AWS,
    "azure": CloudProvider.AZURE,
    "gcp":   CloudProvider.GCP,
}

# Deterministic tie-break order when two clouds score equally — keeps the
# selection stable across runs rather than dict-insertion dependent.
_TIE_BREAK_ORDER = (CloudProvider.AWS, CloudProvider.AZURE, CloudProvider.GCP)

_DEFAULT_CLOUD = CloudProvider.AZURE


class CloudSelectorAgent(BaseAgent):
    name = "cloud_selector"
    description = (
        "Resolves the target cloud provider: honours the user's wizard pick, "
        "else infers the cloud from the SDK usage detected in the code, else "
        "falls back to the platform default."
    )

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        # 1. Explicit user choice from the wizard always wins.
        preferred = getattr(state.config, "preferred_cloud", None)
        if preferred is not None:
            return {"cloud_selection": CloudSelection(
                recommended=preferred,
                justification=f"User-selected provider from pipeline config: {preferred.value}",
            )}

        # 2. No preference → infer from the cloud SDKs the code actually uses.
        inferred, scores = self._infer_cloud_from_code(state)
        if inferred is not None:
            score_str = ", ".join(f"{c}={n}" for c, n in sorted(scores.items()))
            logger.info(
                "[cloud_selector] no preferred_cloud; inferred %s from code "
                "SDK usage (%s)", inferred.value, score_str,
            )
            return {"cloud_selection": CloudSelection(
                recommended=inferred,
                scores={c: str(n) for c, n in scores.items()},
                justification=(
                    f"No preferred_cloud set; inferred '{inferred.value}' from "
                    f"the cloud SDKs detected in the code ({score_str})."
                ),
            )}

        # 3. Nothing in the code points at a cloud → platform default.
        return {"cloud_selection": CloudSelection(
            recommended=_DEFAULT_CLOUD,
            justification=(
                "No preferred_cloud set and no cloud-specific SDK usage detected "
                f"in the code; defaulting to {_DEFAULT_CLOUD.value}."
            ),
        )}

    # ── Inference ────────────────────────────────────────────────────────────

    def _infer_cloud_from_code(
        self, state: PipelineState,
    ) -> tuple[Optional[CloudProvider], dict[str, int]]:
        """Tally the cloud providers implied by the detected cloud resources
        and pick the dominant one.

        Each `CloudResourceRef` carries `properties["provider"]` set by the
        cloud-SDK / dependency / declarative-IaC resolvers.  A resource is
        weighted by `1 + len(iam_actions)` so a heavily-used service counts
        for more than a bare reference, making ties rare; genuine ties fall
        back to a deterministic order.  Returns `(cloud_or_None, scores)`.
        """
        report = getattr(state, "architecture_report", None)
        if report is None:
            return None, {}

        scores: dict[CloudProvider, int] = {}
        for res in (getattr(report, "required_cloud_resources", None) or []):
            props = getattr(res, "properties", None) or {}
            cloud = _PROVIDER_TO_CLOUD.get(str(props.get("provider", "")).lower())
            if cloud is None:
                continue
            weight = 1 + len(getattr(res, "iam_actions", None) or [])
            scores[cloud] = scores.get(cloud, 0) + weight

        # Secondary signal: the secrets backend pins a cloud even when the
        # resource list is sparse (e.g. only a Key Vault / Secrets Manager).
        sb = str(getattr(report, "secrets_backend", "") or "").lower()
        if "aws" in sb:
            scores[CloudProvider.AWS] = scores.get(CloudProvider.AWS, 0) + 1
        elif "azure" in sb or "key_vault" in sb:
            scores[CloudProvider.AZURE] = scores.get(CloudProvider.AZURE, 0) + 1
        elif "gcp" in sb:
            scores[CloudProvider.GCP] = scores.get(CloudProvider.GCP, 0) + 1

        if not scores:
            return None, {}

        # Highest score wins; deterministic tie-break.
        best = max(
            scores,
            key=lambda c: (scores[c], -_TIE_BREAK_ORDER.index(c)),
        )
        return best, {c.value: n for c, n in scores.items()}
