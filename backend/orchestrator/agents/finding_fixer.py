"""Groq-backed fix proposer for security findings.

The deterministic classifier (backend/shared/finding_classifier.py) decides
WHETHER a finding is fixable. This module, for findings that are fixable by
a code change, asks a Groq-hosted LLM to propose the concrete fix
(before / after / reasoning) so the frontend can render it.

Enrichment only — it never changes the fixable verdict. With no Groq key
configured, or on any LLM failure, the finding is simply left without a
`proposed_fix` and nothing else in the pipeline is affected.

Shared by both security agents; currently wired into source_security_scan
(the agent behind the frontend security tab).
"""

import asyncio
import json
import logging
import re
from typing import Iterable

from backend.shared.config import settings
from backend.orchestrator.agents.groq_key_rotator import GroqKeyRotator

logger = logging.getLogger(__name__)

# Any Groq-hosted model works — swap this one constant to change it.
_GROQ_MODEL = "llama-3.3-70b-versatile"
_MAX_CONCURRENCY = 4
_MAX_FINDINGS = 30                       # cap LLM calls per scan
_DEFAULT_FIX_TYPES = ("code_change",)    # which fix_type values to propose for

_SYSTEM_PROMPT = """You are an application security engineer.
You are given ONE security finding and the exact offending code snippet.

Return ONLY a JSON object — no markdown, no prose outside it:
{
  "after": "<the COMPLETE snippet with the vulnerability fixed: the SAME span
            of lines as the input snippet, so it can replace it verbatim.
            Keep every surrounding/context line unchanged — change only what
            the fix requires.>",
  "reasoning": "<1-2 sentences: why this removes the vulnerability>"
}
If you cannot produce a safe fix, return {"after": "", "reasoning": ""}."""


def _build_user_prompt(finding: dict) -> str:
    return "\n".join([
        f"Tool: {finding.get('tool', '')}",
        f"Rule: {finding.get('rule_id', '')}",
        f"Severity: {finding.get('severity', '')}",
        f"File: {finding.get('file', '')}:{finding.get('line', 0)}",
        f"Issue: {finding.get('message', '') or finding.get('title', '')}",
        "",
        "Offending code:",
        "```",
        (finding.get("code") or "").strip(),
        "```",
        "",
        "Propose the fix as the JSON object described.",
    ])


def _parse_fix(text: str) -> dict | None:
    """Pull the {after, reasoning} JSON object out of an LLM reply.

    `before` is intentionally NOT taken from the model — see propose_fixes.
    """
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group())
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    after = str(obj.get("after", "") or "")
    reasoning = str(obj.get("reasoning", "") or "")
    # No `after` → nothing to commit → treat as "no proposal".
    if not after:
        return None
    return {"after": after, "reasoning": reasoning}


def _load_keys() -> list[str]:
    return [
        k for k in (
            getattr(settings, "GROQ_API_KEY_1", None),
            getattr(settings, "GROQ_API_KEY_2", None),
            getattr(settings, "GROQ_API_KEY_3", None),
            getattr(settings, "GROQ_API_KEY", None),
        ) if k
    ]


async def propose_fixes(
    findings: list[dict],
    *,
    fix_types: Iterable[str] = _DEFAULT_FIX_TYPES,
    max_findings: int = _MAX_FINDINGS,
) -> None:
    """Enrich (in place) every fixable code-change finding with a Groq-proposed
    `proposed_fix` = {before, after, reasoning}.

    Safe to call unconditionally: no keys, no eligible findings, or LLM errors
    all degrade to a no-op.
    """
    wanted = set(fix_types)
    targets = [
        f for f in findings
        if f.get("fixable")
        and f.get("fix_type") in wanted
        and (f.get("code") or "").strip()
    ][:max_findings]
    if not targets:
        return

    keys = _load_keys()
    if not keys:
        logger.info("[finding_fixer] no Groq API key configured — skipping fix proposals")
        return

    try:
        from langchain_groq import ChatGroq
        from langchain.messages import HumanMessage, SystemMessage
    except Exception as exc:
        logger.warning("[finding_fixer] langchain_groq unavailable: %s", exc)
        return

    rotator = GroqKeyRotator(keys=keys)
    sem = asyncio.Semaphore(_MAX_CONCURRENCY)

    def _invoke(prompt: str) -> str:
        """Sync Groq call; rotates the key on a rate-limit error."""
        for _ in range(len(rotator.keys)):
            llm = ChatGroq(
                api_key=rotator.get_current_key(),
                model=_GROQ_MODEL,
                temperature=0.1,
            )
            try:
                resp = llm.invoke([
                    SystemMessage(content=_SYSTEM_PROMPT),
                    HumanMessage(content=prompt),
                ])
                return (resp.content or "").strip()
            except Exception as exc:
                if rotator.is_rate_limit_error(exc):
                    rotator.mark_key_exhausted()
                    if rotator.get_next_available_key():
                        continue
                raise
        raise RuntimeError("all Groq keys exhausted")

    async def _one(finding: dict) -> None:
        async with sem:
            try:
                text = await asyncio.to_thread(_invoke, _build_user_prompt(finding))
                fix = _parse_fix(text)
                if fix:
                    # `before` MUST be the snippet read verbatim from the file,
                    # never the model's paraphrase: the commit step does an
                    # exact find-and-replace of `before`, and an LLM-echoed
                    # before drifts (whitespace/trimmed lines) → "snippet not
                    # found", 0 files committed.
                    finding["proposed_fix"] = {
                        "before": finding.get("code") or "",
                        "after": fix["after"],
                        "reasoning": fix["reasoning"],
                    }
            except Exception as exc:
                logger.debug(
                    "[finding_fixer] fix proposal failed for %s: %s",
                    finding.get("rule_id", "?"), exc,
                )

    await asyncio.gather(*(_one(f) for f in targets))
    proposed = sum(1 for f in targets if f.get("proposed_fix"))
    logger.info(
        "[finding_fixer] proposed fixes for %d/%d code-change findings",
        proposed, len(targets),
    )
