"""LLM enrichment of Layer-1 RESIDUALS — runs inside code_intelligence,
after the deterministic report is assembled.

Two best-effort, non-blocking annotations.  Neither mutates a
deterministic bucket; both write to SEPARATE provenance-tagged fields
that the frontend surfaces for USER validation:

  * classify_unresolved_edges  → report.inferred_saas
      "this unmapped outbound call is managed SaaS (Stripe/OpenAI…) →
       nothing to provision."
  * suggest_review_env_vars    → report.review_env_var_suggestions
      a SUGGESTED secret-vs-config bucket for the ambiguous `review`
      vars.  The deterministic `review_env_vars` (fail-safe → Secret)
      is left UNTOUCHED; the suggestion is advisory until the user
      confirms it in the UI.

Contract (Layer-2/Layer-3 discipline):
  * input = structured fields only, never raw code
  * output anchored to items that actually exist (raw_value / var name);
    hallucinated / extra / out-of-vocabulary entries are dropped
  * no LLM key, parse failure, rate-limit, any error → return [] and
    continue.  Can never fail the pipeline or change a security bucket.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from backend.shared.config import settings
from backend.shared.schemas.pipeline_state import (
    InferredExternalSaaS,
    ReviewEnvVarSuggestion,
)

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 3
_MAX_ITEMS = 60
_CATEGORIES = {
    "payment", "ai", "email", "sms", "observability", "storage",
    "auth", "cdn", "search", "queue", "database", "other", "unknown",
}
_CONFIDENCE = {"low", "medium", "high"}
_BUCKETS = {"secret", "config"}


def _keys() -> list[str]:
    return [k for k in (
        getattr(settings, "GROQ_API_KEY_1", None),
        getattr(settings, "GROQ_API_KEY_2", None),
        getattr(settings, "GROQ_API_KEY_3", None),
    ) if k]


async def _ask(system: str, user: str) -> Any | None:
    """One bounded LLM round-trip → parsed JSON, or None on any failure.
    Rotates through available keys on error/rate-limit."""
    keys = _keys()
    if not keys:
        return None
    try:
        from langchain_groq import ChatGroq
        from langchain.messages import HumanMessage, SystemMessage
        import asyncio
    except Exception as exc:  # pragma: no cover
        logger.warning("[llm_enrichment] LLM libs unavailable: %r", exc)
        return None

    last = ""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        key = keys[(attempt - 1) % len(keys)]
        try:
            llm = ChatGroq(api_key=key, model="llama-3.3-70b-versatile",
                           temperature=0.0)
            sys_p = system + (
                f"\n\nPrevious answer rejected: {last}. Return ONLY a valid "
                "JSON array, one object per input, identifiers echoed "
                "exactly." if last else ""
            )
            resp = await asyncio.to_thread(
                llm.invoke,
                [SystemMessage(content=sys_p), HumanMessage(content=user)],
            )
            text = (resp.content or "").strip()
            if text.startswith("```"):
                text = text.split("```", 2)[1]
                if text[:4].lower() == "json":
                    text = text[4:]
                text = text.strip().rstrip("`").strip()
            data = json.loads(text)
            if isinstance(data, list):
                return data
            last = "top-level value is not a JSON array"
        except json.JSONDecodeError as exc:
            last = f"invalid JSON: {exc}"
        except Exception as exc:
            last = str(exc)
            logger.warning("[llm_enrichment] attempt %d: %s",
                            attempt, last[:120])
    logger.info("[llm_enrichment] exhausted %d attempts (%s) — skip",
                _MAX_ATTEMPTS, last[:100])
    return None


_SAAS_SYS = (
    "You classify outbound network dependencies a static analyzer "
    "detected but could not map to an internal service. Given a JSON "
    "array (hostname / env-var / raw value only — NO source code), for "
    "EACH element in the SAME order output one object: "
    '{"raw_value": <echo EXACTLY>, "provider": <lowercase vendor or '
    '"unknown">, "category": one of [payment,ai,email,sms,observability,'
    "storage,auth,cdn,search,queue,database,other,unknown], "
    '"managed": true if third-party SaaS, "confidence": '
    "[low,medium,high]}. Output ONLY a JSON array, exactly one object "
    "per input, same order. NEVER invent entries; if unsure use "
    '"unknown"/"unknown"/"low".'
)


async def classify_unresolved_edges(report: Any) -> list[InferredExternalSaaS]:
    edges = list(getattr(report, "unresolved_edges", []) or [])[:_MAX_ITEMS]
    anchors = {(getattr(e, "raw_value", "") or "").strip()
               for e in edges if (getattr(e, "raw_value", "") or "").strip()}
    if not anchors:
        return []
    by = {(getattr(e, "raw_value", "") or "").strip(): e for e in edges}
    payload = json.dumps([{
        "raw_value": (getattr(e, "raw_value", "") or "").strip(),
        "hostname": getattr(e, "attempted_hostname", None) or "",
        "env_var": getattr(e, "attempted_env_var", None) or "",
        "closest_match": getattr(e, "closest_match", None) or "",
        "protocol": getattr(e, "protocol", "") or "",
    } for e in edges], ensure_ascii=False)

    data = await _ask(_SAAS_SYS, payload)
    if not data:
        return []
    out: list[InferredExternalSaaS] = []
    seen: set[str] = set()
    for it in data:
        if not isinstance(it, dict):
            continue
        rv = str(it.get("raw_value", "")).strip()
        if rv not in anchors or rv in seen:
            continue
        seen.add(rv)
        cat = str(it.get("category", "unknown")).lower()
        conf = str(it.get("confidence", "low")).lower()
        out.append(InferredExternalSaaS(
            raw_value=rv,
            from_service=getattr(by[rv], "from_service", None),
            provider=str(it.get("provider", "unknown")).lower()[:40] or "unknown",
            category=cat if cat in _CATEGORIES else "unknown",
            managed=bool(it.get("managed", True)),
            confidence=conf if conf in _CONFIDENCE else "low",
            source="llm-inferred",
        ))
    if out:
        logger.info("[llm_enrichment] SaaS-classified %d/%d unresolved edges",
                    len(out), len(edges))
    return out


_REVIEW_SYS = (
    "You SUGGEST whether each ambiguous environment variable is a SECRET "
    "(credential/token/key/password — must go in a Secret) or CONFIG "
    "(non-sensitive setting — host, port, level, flag, URL without "
    "creds). You are given ONLY variable names. For EACH, in the SAME "
    'order, output {"name": <echo EXACTLY>, "suggested_bucket": '
    '"secret" | "config", "reason": <short>, "confidence": '
    "[low,medium,high]}. This is a SUGGESTION a human will confirm — be "
    "conservative: if a name could plausibly hold a credential, suggest "
    '"secret". Output ONLY a JSON array, one object per input, same '
    "order, names echoed exactly. NEVER invent names."
)


async def suggest_review_env_vars(report: Any) -> list[ReviewEnvVarSuggestion]:
    names = [str(n) for n in (getattr(report, "review_env_vars", []) or [])][:_MAX_ITEMS]
    anchors = {n for n in names if n}
    if not anchors:
        return []
    payload = json.dumps(names, ensure_ascii=False)
    data = await _ask(_REVIEW_SYS, payload)
    if not data:
        return []
    out: list[ReviewEnvVarSuggestion] = []
    seen: set[str] = set()
    for it in data:
        if not isinstance(it, dict):
            continue
        nm = str(it.get("name", "")).strip()
        if nm not in anchors or nm in seen:
            continue
        seen.add(nm)
        b = str(it.get("suggested_bucket", "secret")).lower()
        conf = str(it.get("confidence", "low")).lower()
        out.append(ReviewEnvVarSuggestion(
            name=nm,
            suggested_bucket=b if b in _BUCKETS else "secret",  # fail-safe
            reason=str(it.get("reason", ""))[:200],
            confidence=conf if conf in _CONFIDENCE else "low",
            source="llm-inferred",
        ))
    if out:
        logger.info("[llm_enrichment] suggested buckets for %d/%d review vars",
                    len(out), len(names))
    return out


async def enrich_report(report: Any) -> None:
    """Run both enrichments in place on the report's tagged fields.
    Best-effort: any failure leaves the deterministic report intact."""
    try:
        saas = await classify_unresolved_edges(report)
        if saas:
            report.inferred_saas = saas
    except Exception as exc:
        logger.warning("[llm_enrichment] edge classify failed: %r", exc)
    try:
        revs = await suggest_review_env_vars(report)
        if revs:
            report.review_env_var_suggestions = revs
    except Exception as exc:
        logger.warning("[llm_enrichment] review-var suggest failed: %r", exc)
