"""Dockerfile parser.

Extracts the deployment-relevant directives from a Dockerfile's source:

    FROM       → base image(s) — last FROM is the runtime stage for
                 multi-stage builds; earlier ones are builders
    EXPOSE     → ports (one or more per directive, space-separated)
    CMD        → runtime command (exec form OR shell form)
    ENTRYPOINT → runtime entrypoint (combined with CMD on container start)
    WORKDIR    → working directory in the final layer
    USER       → run-as user (empty means root)
    HEALTHCHECK → health check command + interval/timeout/retries
    ARG, ENV   → build/runtime env vars (useful for tracing defaults)

Used by the agent's report-assembly to:
  * populate `base_image` (currently empty even when has_dockerfile=True)
  * override framework-default port with Dockerfile-EXPOSE port (authoritative)
  * confirm/refine entry_point and start_command
  * provide build-stage info to the future Dockerfile synthesizer
    (so it can know "the existing Dockerfile uses multi-stage, the
    runtime is alpine-based" etc.)
"""

from __future__ import annotations

import logging
import re
import shlex
from typing import Any

logger = logging.getLogger(__name__)


# Match `FROM <image>[:tag][@digest] [AS stage_name]` — case-insensitive.
_FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=[^\s]+\s+)?"  # optional --platform=linux/amd64
    r"(?P<image>[^\s]+)"
    r"(?:\s+AS\s+(?P<stage>\S+))?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_EXPOSE_RE = re.compile(r"^\s*EXPOSE\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_CMD_RE        = re.compile(r"^\s*CMD\s+(.+?)\s*$",        re.IGNORECASE | re.MULTILINE)
_ENTRYPOINT_RE = re.compile(r"^\s*ENTRYPOINT\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_WORKDIR_RE    = re.compile(r"^\s*WORKDIR\s+(\S+)\s*$",    re.IGNORECASE | re.MULTILINE)
_USER_RE       = re.compile(r"^\s*USER\s+(\S+)\s*$",       re.IGNORECASE | re.MULTILINE)
_HEALTHCHECK_RE = re.compile(
    r"^\s*HEALTHCHECK\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE,
)
_ENV_RE = re.compile(r"^\s*ENV\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_ARG_RE = re.compile(r"^\s*ARG\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def _collapse_continuations(text: str) -> str:
    """Join backslash-continued lines so multi-line directives parse as one."""
    # ` \` followed by newline is a line-continuation in Dockerfile syntax.
    return re.sub(r"\\\s*\r?\n", " ", text)


def _strip_comments(text: str) -> str:
    """Strip `# comment` lines but leave `#!shebang` and `# syntax=` directives.

    The official Dockerfile spec has parser directives (`# syntax=docker/...`)
    that appear in the first lines before any FROM.  We leave those alone
    but drop standalone comment lines.
    """
    out_lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#") and not (
            stripped.startswith("# syntax=") or stripped.startswith("# escape=")
        ):
            continue
        out_lines.append(line)
    return "\n".join(out_lines)


def _parse_exec_or_shell(arg: str) -> str:
    """Parse `CMD`/`ENTRYPOINT` value (exec form OR shell form) → flat command.

    Exec form:   CMD ["python", "-m", "app.main", "--port", "8000"]
    Shell form:  CMD python -m app.main --port 8000

    For the synthesizer we want a single string command, so both forms are
    normalized to: `python -m app.main --port 8000`.
    """
    s = arg.strip()
    # Exec form is a JSON-ish array.
    if s.startswith("[") and s.endswith("]"):
        try:
            import json
            parts = json.loads(s)
            if isinstance(parts, list):
                return " ".join(str(p) for p in parts)
        except Exception:
            # Fall through to shell-form treatment
            pass
    return s


def _extract_ports(directive_value: str) -> list[int]:
    """Parse `EXPOSE 8080 443` or `EXPOSE 8080/tcp` → [8080, 443] / [8080]."""
    ports: list[int] = []
    for tok in directive_value.split():
        # Strip protocol suffix like "/tcp" or "/udp"
        num = tok.split("/", 1)[0]
        try:
            p = int(num)
            if 1 <= p <= 65535:
                ports.append(p)
        except ValueError:
            continue
    return ports


def parse_dockerfile(content: str) -> dict[str, Any]:
    """Parse a Dockerfile's source text into a structured fact dict.

    Returns:
        {
            "stages":      [{"image": "python:3.11-slim", "name": "build"}, ...],
            "base_image":  str,    # LAST FROM (runtime stage)
            "builder_image": str,  # FIRST FROM if multi-stage, else ""
            "is_multistage": bool,
            "exposed_ports": [int, ...],
            "cmd":         str,    # normalized to flat command string
            "entrypoint":  str,
            "workdir":     str,
            "user":        str,
            "healthcheck": str,
            "env":         {"KEY": "value"},
            "args":        {"KEY": "default_or_empty"},
        }
    Returns a dict with empty/zero fields if the content is empty or unparseable.
    """
    out: dict[str, Any] = {
        "stages": [],
        "base_image": "",
        "builder_image": "",
        "is_multistage": False,
        "exposed_ports": [],
        "cmd": "",
        "entrypoint": "",
        "workdir": "",
        "user": "",
        "healthcheck": "",
        "env": {},
        "args": {},
    }
    if not isinstance(content, str) or not content.strip():
        return out

    text = _strip_comments(_collapse_continuations(content))

    # ── Stages ────────────────────────────────────────────────────────────
    stages: list[dict[str, str]] = []
    for m in _FROM_RE.finditer(text):
        stages.append({
            "image": m.group("image"),
            "name":  m.group("stage") or "",
        })
    out["stages"] = stages
    if stages:
        # In multi-stage Dockerfiles, the LAST FROM is the runtime image.
        # Anything in between is a builder used only at build time.
        out["base_image"] = stages[-1]["image"]
        out["is_multistage"] = len(stages) > 1
        if out["is_multistage"]:
            out["builder_image"] = stages[0]["image"]

    # ── EXPOSE ────────────────────────────────────────────────────────────
    all_ports: list[int] = []
    for m in _EXPOSE_RE.finditer(text):
        all_ports.extend(_extract_ports(m.group(1)))
    # Dedupe while preserving order
    seen: set[int] = set()
    out["exposed_ports"] = [p for p in all_ports if not (p in seen or seen.add(p))]

    # ── CMD / ENTRYPOINT ─────────────────────────────────────────────────
    # Last occurrence wins (Dockerfile semantics: subsequent CMDs override).
    cmd_matches = list(_CMD_RE.finditer(text))
    if cmd_matches:
        out["cmd"] = _parse_exec_or_shell(cmd_matches[-1].group(1))
    ep_matches = list(_ENTRYPOINT_RE.finditer(text))
    if ep_matches:
        out["entrypoint"] = _parse_exec_or_shell(ep_matches[-1].group(1))

    # ── WORKDIR / USER ───────────────────────────────────────────────────
    wd_matches = list(_WORKDIR_RE.finditer(text))
    if wd_matches:
        out["workdir"] = wd_matches[-1].group(1)
    usr_matches = list(_USER_RE.finditer(text))
    if usr_matches:
        out["user"] = usr_matches[-1].group(1)

    # ── HEALTHCHECK ──────────────────────────────────────────────────────
    hc_matches = list(_HEALTHCHECK_RE.finditer(text))
    if hc_matches:
        out["healthcheck"] = hc_matches[-1].group(1).strip()

    # ── ENV / ARG (best-effort key=value parsing) ────────────────────────
    for m in _ENV_RE.finditer(text):
        for k, v in _parse_kv_pairs(m.group(1)):
            out["env"][k] = v
    for m in _ARG_RE.finditer(text):
        for k, v in _parse_kv_pairs(m.group(1)):
            out["args"][k] = v

    return out


def _parse_kv_pairs(s: str) -> list[tuple[str, str]]:
    """Parse `KEY=value KEY2="quoted value"` Dockerfile-style key/value lists."""
    pairs: list[tuple[str, str]] = []
    try:
        tokens = shlex.split(s, posix=True)
    except ValueError:
        # shlex chokes on unbalanced quotes; fall back to naive split
        tokens = s.split()
    for t in tokens:
        if "=" in t:
            k, v = t.split("=", 1)
            pairs.append((k.strip(), v.strip()))
        else:
            # `ENV KEY value` form (no `=`): take next token as value.
            # Without context we can't pair them here, so skip.
            continue
    return pairs


def derive_runtime_command(parsed: dict[str, Any]) -> str:
    """Produce a single runtime command string from CMD + ENTRYPOINT.

    Dockerfile semantics: when both are present, CMD provides default args to
    ENTRYPOINT.  In exec form this is `<entrypoint_argv> <cmd_argv>`.  In
    shell form CMD overrides ENTRYPOINT entirely.

    For our purposes (synthesizer's CMD string + report's start_command), the
    concatenation is the right semantic for exec-form; the bare CMD for shell.
    """
    ep = parsed.get("entrypoint", "")
    cmd = parsed.get("cmd", "")
    if ep and cmd:
        return f"{ep} {cmd}".strip()
    return ep or cmd
