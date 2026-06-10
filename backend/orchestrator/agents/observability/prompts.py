"""LLM remediation reasoning for the deploy → observe → remediate loop.

Given an apply/health error and the fixed catalogue of allowed actions, this
returns a **structured decision** `{action, reason}` constrained to
`{retry, rollback, abort}` (design doc §3 `prompts.py`). The model only
*selects* an action — it never emits shell commands; the effect lives in
`actions.py`.

Determinism & safety:
  * `classify_transient` is a pure, name-driven heuristic for errors that are
    worth a single retry (throttling, eventual consistency, lock contention).
  * `deterministic_decision` is the always-available fallback: retry once on a
    transient class while attempts remain, otherwise roll back. It is what runs
    when no LLM is configured, the call fails, or the model returns garbage.
  * `decide_remediation` layers the LLM on top of that fallback and validates
    its answer against the allowed set before trusting it.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

ALLOWED_ACTIONS = ("retry", "rollback", "abort")

# Error signatures that are commonly transient — a single retry is reasonable
# before tearing infra down. Matched case-insensitively as substrings.
_TRANSIENT_PATTERNS = (
    "throttl", "rate limit", "ratelimit", "429", "too many requests",
    "timeout", "timed out", "deadline exceeded",
    "temporarily unavailable", "service unavailable", "503", "500 internal",
    "connection reset", "connection refused", "eof", "tls handshake",
    "eventual consistency", "not found yet", "does not exist yet",
    "still creating", "in progress", "operation is not done",
    "state blob is already locked", "error acquiring the state lock",
    "conflict", "429 too many", "retry", "try again",
)

# Signatures that are clearly NOT transient — a retry just reproduces them, so
# the fallback prefers rollback (or abort) over burning another apply.
_PERMANENT_PATTERNS = (
    "invalid", "not authorized", "unauthorized", "forbidden", "403",
    "authentication failed", "quota exceeded", "quotaexceeded",
    "already exists", "insufficient", "not supported", "unsupported",
    "invalid credentials", "subscriptionnotfound", "skucapacity",
)


def classify_transient(error: str) -> bool:
    """True when the error looks worth a single retry. Permanent signatures win
    over transient ones (e.g. 'invalid ... timeout' is treated as permanent)."""
    e = (error or "").lower()
    if any(p in e for p in _PERMANENT_PATTERNS):
        return False
    return any(p in e for p in _TRANSIENT_PATTERNS)


def deterministic_decision(*, error: str, attempt: int, max_attempts: int) -> dict:
    """The LLM-free fallback decision. Retry once on a transient error while
    attempts remain; otherwise roll back the partial apply."""
    if attempt < max_attempts and classify_transient(error):
        return {
            "action": "retry",
            "reason": "transient error class with retries remaining",
            "source": "deterministic",
        }
    return {
        "action": "rollback",
        "reason": "non-transient failure or retries exhausted — destroy partial infra",
        "source": "deterministic",
    }


SYSTEM_PROMPT = (
    "You are the remediation controller for an infrastructure deployment that "
    "runs `terraform apply` against a cloud subscription. An apply (or its "
    "post-apply health check) has failed. Choose exactly ONE remediation from "
    "this fixed set:\n"
    '  - "retry":    re-run apply; ONLY appropriate for transient errors '
    "(throttling, rate limits, eventual consistency, lock contention, timeouts) "
    "AND only if attempts remain.\n"
    '  - "rollback": run `terraform destroy` to remove partially-created '
    "resources; the safe default for a real configuration/permission/quota error "
    "so no orphaned billable infra is left behind.\n"
    '  - "abort":    stop WITHOUT destroying, preserving state for manual '
    "debugging; choose only when destroying would lose information needed to "
    "diagnose and the leftover resources are acceptable to keep briefly.\n\n"
    "You never invent commands. Respond with STRICT JSON only, no prose, no code "
    'fences: {"action": "retry|rollback|abort", "reason": "<one short sentence>"}.'
)


def build_user_prompt(*, error: str, attempt: int, max_attempts: int,
                      phase: str = "apply") -> str:
    transient = classify_transient(error)
    return (
        f"Phase: {phase}\n"
        f"Attempt: {attempt} of {max_attempts} "
        f"({'retries remain' if attempt < max_attempts else 'no retries remain'})\n"
        f"Heuristic transient classification: {transient}\n"
        f"Error (tail):\n{(error or '').strip()[-1500:]}\n\n"
        "Return the JSON decision."
    )


def parse_decision(text: str) -> Optional[dict]:
    """Parse an LLM response into a validated {action, reason} dict, or None if
    it isn't usable. Tolerates stray prose/code-fences around the JSON object."""
    if not text:
        return None
    raw = text.strip()
    # Pull the first {...} block out of any surrounding chatter / fences.
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    action = str(obj.get("action", "")).strip().lower()
    if action not in ALLOWED_ACTIONS:
        return None
    reason = str(obj.get("reason", "")).strip() or "(no reason given)"
    return {"action": action, "reason": reason[:300], "source": "llm"}


async def decide_remediation(
    *,
    error: str,
    attempt: int,
    max_attempts: int,
    phase: str = "apply",
    llm_call: Optional[Callable[[str, str], Awaitable[str]]] = None,
) -> dict:
    """Decide the next remediation action.

    `llm_call(system_prompt, user_prompt) -> str` is an async callable wrapping
    the model. When it's absent, fails, or returns an unparseable/disallowed
    answer, we fall back to `deterministic_decision`. The LLM may not promote a
    `retry` when no attempts remain — that guard is enforced here, not trusted
    to the model.
    """
    fallback = deterministic_decision(error=error, attempt=attempt, max_attempts=max_attempts)
    if llm_call is None:
        return fallback
    try:
        text = await llm_call(
            SYSTEM_PROMPT,
            build_user_prompt(error=error, attempt=attempt,
                              max_attempts=max_attempts, phase=phase),
        )
        decision = parse_decision(text)
    except Exception as exc:                       # any LLM/transport failure
        logger.info("[observability] remediation LLM call failed: %s", exc)
        return fallback
    if decision is None:
        return fallback
    # Safety override: never let the model retry past the bound.
    if decision["action"] == "retry" and attempt >= max_attempts:
        return {
            "action": "rollback",
            "reason": "model chose retry but no attempts remain — rolling back",
            "source": "llm+guard",
        }
    return decision
