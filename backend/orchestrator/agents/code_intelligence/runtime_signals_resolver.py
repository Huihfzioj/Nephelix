"""Phase 2 / Track D — Runtime Signal Resolver.

Populates `ServiceInfo.runtime_signals` with cross-cutting hints that
bend the deployment shape but don't change the kind itself:

  * `needs_gpu`              — picked from torch/tensorflow/jax/cupy/
                               onnxruntime-gpu/vllm imports + cuda
                               device calls + HuggingFace
                               `from_pretrained(...)` references +
                               Dockerfile FROM nvidia/cuda images.
  * `long_lived_connections` — WebSocket / SSE / gRPC streaming
                               endpoints declared in source.  Triggers
                               sticky-sessions in the proposer.
  * `sticky_sessions`        — True when long_lived_connections=True;
                               also True for explicit signals like
                               session-affinity middleware (rare).
  * `spot_eligible`          — Derived from kind: CRON_JOB / BATCH_JOB
                               are inherently retryable so safe to put
                               on spot/preemptible; SERVICE / FUNCTION /
                               WORKER / STATIC_SITE stay False by default.
  * `gpu_kind`               — Specific accelerator hint (`nvidia-t4`,
                               `a10g`, …) extracted from Dockerfile or
                               comments when present.  Empty otherwise.
  * `model_files`            — HuggingFace model identifiers passed to
                               `from_pretrained(...)`.  File-system
                               enumeration of `*.pt`/`*.onnx`/… is left
                               for a follow-up (needs `find` not grep).

Same pattern as cloud_sdk / workload_kind: one coarse grep mega-pattern
for the sandbox round-trip; the precise per-pattern logic re-applies
host-side via `scan_text` / `scan_grep_lines`.
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from typing import Iterable

from backend.shared.schemas.pipeline_state import (
    ServiceInfo, ServiceKind, RuntimeSignals,
)


# ── Hit type ─────────────────────────────────────────────────────────────────

@dataclass
class SignalHit:
    """One detected signal — narrow vocabulary so the resolver can roll
    them into the bool fields of `RuntimeSignals` without ambiguity."""
    kind:       str            # "gpu" | "websocket" | "sse" | "grpc_stream" | "huggingface_model"
    file:       str
    line:       int
    sdk_label:  str            # "torch.cuda", "fastapi.websocket", "actioncable", …
    detail:     str = ""       # extracted name (e.g. HF model id)
    snippet:    str = ""


# Closed vocabulary for SignalHit.kind — guards against typo-driven drift.
_ALLOWED_HIT_KINDS = frozenset({
    "gpu", "websocket", "sse", "grpc_stream", "huggingface_model",
})


# ── Patterns ────────────────────────────────────────────────────────────────
# Each entry: (regex, hit_kind, sdk_label, detail_group_idx).
# `detail_group_idx=0` means no extractable detail on the same line.

_PATTERNS: tuple[tuple[str, str, str, int], ...] = (
    # ── GPU: source-side ────────────────────────────────────────────
    (r"""\btorch\.cuda\.is_available\b""",        "gpu", "torch.cuda", 0),
    (r"""\.to\(\s*['"]cuda(?::\d+)?['"]\s*\)""", "gpu", "torch.to(cuda)", 0),
    (r"""device\s*=\s*['"]cuda(?::\d+)?['"]""",  "gpu", "torch.device=cuda", 0),
    (r"""\.cuda\s*\(\s*\)""",                      "gpu", "torch.cuda()", 0),
    (r"""tf\.config\.experimental\.list_physical_devices\s*\(\s*['"]GPU['"]""",
        "gpu", "tensorflow.GPU", 0),
    (r"""tf\.distribute\.MirroredStrategy""",      "gpu", "tensorflow.mirrored", 0),
    (r"""\bimport\s+cupy\b""",                      "gpu", "cupy", 0),
    (r"""\bfrom\s+vllm\b""",                        "gpu", "vllm", 0),
    (r"""\bfrom\s+bitsandbytes\b""",                "gpu", "bitsandbytes", 0),
    (r"""\bimport\s+jax\b""",                       "gpu", "jax", 0),
    (r"""@cuda\.jit\b""",                           "gpu", "numba.cuda.jit", 0),
    (r"""onnxruntime-gpu""",                        "gpu", "onnxruntime-gpu", 0),
    # Dockerfile FROM line — only flag if it's an obvious NVIDIA image.
    (r"""^FROM\s+(?:nvidia/|nvcr\.io/)""",         "gpu", "dockerfile.nvidia", 0),
    (r"""^FROM\s+\S+:[^\s]*cuda""",                "gpu", "dockerfile.cuda-tag", 0),

    # ── HuggingFace model references (also imply GPU likelihood) ───
    (r"""\.from_pretrained\(\s*['"]([^'"]+)['"]""", "huggingface_model", "hf.from_pretrained", 1),
    (r"""AutoModel(?:ForCausalLM|ForSeq2SeqLM)?\.from_pretrained""",
        "huggingface_model", "hf.AutoModel", 0),

    # ── WebSocket endpoints ────────────────────────────────────────
    # Python — FastAPI / Starlette
    (r"""@\w+\.websocket\s*\(""",                   "websocket", "fastapi.websocket", 0),
    (r"""\bfrom\s+fastapi\s+import\s+.*WebSocket""", "websocket", "fastapi.import", 0),
    (r"""\bfrom\s+starlette\.websockets\b""",       "websocket", "starlette.websockets", 0),
    (r"""WebSocketDisconnect""",                    "websocket", "starlette.disconnect", 0),
    # Python — Flask-SocketIO
    (r"""\bfrom\s+flask_socketio\b""",              "websocket", "flask_socketio", 0),
    (r"""@socketio\.on\s*\(""",                     "websocket", "flask_socketio.on", 0),
    # Python — Django Channels
    (r"""\bfrom\s+channels\b""",                    "websocket", "django.channels", 0),
    (r"""AsyncWebsocketConsumer""",                 "websocket", "channels.consumer", 0),
    # Python — websockets / aiohttp
    (r"""\bwebsockets\.serve\s*\(""",               "websocket", "websockets.serve", 0),
    (r"""ws_handler\s*=""",                          "websocket", "aiohttp.ws_handler", 0),
    # JS/TS — Socket.io / ws / NestJS
    (r"""\bfrom\s+['"]socket\.io(?:-client)?['"]""", "websocket", "socket.io", 0),
    (r"""require\(\s*['"]socket\.io['"]\s*\)""",    "websocket", "socket.io.require", 0),
    (r"""\bfrom\s+['"]ws['"]""",                     "websocket", "ws", 0),
    (r"""require\(\s*['"]ws['"]\s*\)""",            "websocket", "ws.require", 0),
    (r"""new\s+WebSocket\s*\(""",                    "websocket", "browser.WebSocket", 0),
    (r"""@WebSocketGateway\s*\(""",                  "websocket", "nestjs.WebSocketGateway", 0),
    # Java / Spring
    (r"""@MessageMapping\b""",                       "websocket", "spring.MessageMapping", 0),
    (r"""@SendTo\b""",                               "websocket", "spring.SendTo", 0),
    (r"""@ServerEndpoint\b""",                       "websocket", "jakarta.ServerEndpoint", 0),
    (r"""implements\s+WebSocketHandler""",          "websocket", "spring.WebSocketHandler", 0),
    # Go
    (r"""\bgorilla/websocket\b""",                   "websocket", "gorilla.websocket", 0),
    (r"""\bnhooyr/websocket\b""",                    "websocket", "nhooyr.websocket", 0),
    # Ruby ActionCable
    (r"""ApplicationCable::""",                      "websocket", "rails.actioncable", 0),
    (r"""ActionCable\.server""",                     "websocket", "rails.actioncable.server", 0),
    # .NET SignalR
    (r"""\bclass\s+\w+\s*:\s*Hub\b""",              "websocket", "signalr.Hub", 0),
    (r"""IHubContext""",                             "websocket", "signalr.IHubContext", 0),

    # ── Server-Sent Events ─────────────────────────────────────────
    (r"""text/event-stream""",                       "sse", "content-type", 0),
    (r"""EventSourceResponse\s*\(""",                "sse", "sse-starlette", 0),
    (r"""new\s+EventSource\s*\(""",                  "sse", "browser.EventSource", 0),
    (r"""\bStreamingResponse\b.*media_type""",      "sse", "starlette.streaming", 0),

    # ── gRPC streaming ─────────────────────────────────────────────
    (r"""\bstream\s+\w+\s*\(""",                    "grpc_stream", "proto.stream", 0),
    (r"""_pb2_grpc\b""",                              "grpc_stream", "grpc.generated", 0),
    (r"""add_\w+Servicer_to_server""",              "grpc_stream", "grpc.servicer", 0),
    (r"""@grpc\.aio\.async_generator""",            "grpc_stream", "grpc.async_generator", 0),
)


# ── Mega-pattern for one-shot sandbox grep ───────────────────────────────────

_GREP_TRIGGERS: tuple[str, ...] = (
    # GPU
    r"torch\.cuda", r"\.to\(['\"]cuda", r"device\s*=\s*['\"]cuda",
    r"\.cuda\(", r"list_physical_devices\(['\"]GPU",
    r"\bimport\s+cupy\b", r"from\s+vllm\b", r"from\s+bitsandbytes\b",
    r"\bimport\s+jax\b", r"@cuda\.jit",
    r"^FROM\s+nvidia/", r"^FROM\s+nvcr\.io/", r"^FROM\s+\S+:[^\s]*cuda",
    r"\.from_pretrained\(", r"AutoModel.*\.from_pretrained",
    # WebSocket
    r"@\w+\.websocket\(",
    r"from\s+fastapi\s+import\s+.*WebSocket",
    r"from\s+starlette\.websockets\b",
    r"WebSocketDisconnect",
    r"from\s+flask_socketio\b", r"@socketio\.on\(",
    r"from\s+channels\b", r"AsyncWebsocketConsumer",
    r"websockets\.serve\(",
    r"from\s+['\"]socket\.io",
    r"from\s+['\"]ws['\"]", r"require\(['\"]ws['\"]",
    r"new\s+WebSocket\(", r"@WebSocketGateway\(",
    r"@MessageMapping\b", r"@SendTo\b", r"@ServerEndpoint\b",
    r"implements\s+WebSocketHandler",
    r"gorilla/websocket", r"nhooyr/websocket",
    r"ApplicationCable::", r"ActionCable\.server",
    r"class\s+\w+\s*:\s*Hub\b", r"IHubContext",
    # SSE
    r"text/event-stream", r"EventSourceResponse\(", r"new\s+EventSource\(",
    # gRPC streaming
    r"\bstream\s+\w+\s*\(",
    r"_pb2_grpc\b",
    r"add_\w+Servicer_to_server",
)


def build_grep_megapattern() -> str:
    """Coarse ERE matching any line that hints at a runtime signal."""
    return "(" + "|".join(_GREP_TRIGGERS) + ")"


# ── Scanners ────────────────────────────────────────────────────────────────

_COMPILED = tuple(
    (re.compile(p), kind, label, g) for p, kind, label, g in _PATTERNS
)


def scan_text(text: str, file: str) -> list[SignalHit]:
    """Line-oriented scan; comments dropped, kinds restricted to the
    closed vocabulary."""
    out: list[SignalHit] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        # Code comments — drop.  Allow Dockerfile / YAML "FROM" lines.
        if stripped.startswith(("#", "//", "/*", "*")):
            # `# something cuda blah` shouldn't fire; allow no exceptions.
            continue
        for regex, kind, label, g in _COMPILED:
            if kind not in _ALLOWED_HIT_KINDS:
                continue
            m = regex.search(line)
            if not m:
                continue
            detail = ""
            if g and m.lastindex and m.lastindex >= g:
                try:
                    detail = m.group(g) or ""
                except IndexError:
                    detail = ""
            out.append(SignalHit(
                kind=kind, file=file, line=lineno,
                sdk_label=label, detail=detail, snippet=line[:200],
            ))
    return out


def scan_grep_lines(lines: Iterable[str]) -> list[SignalHit]:
    """Re-scan `filepath:lineno:content` strings from the sandbox grep."""
    out: list[SignalHit] = []
    for raw in lines:
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        filepath, lineno_s, content = parts
        try:
            base_line = int(lineno_s)
        except ValueError:
            continue
        for h in scan_text(content, filepath):
            h.line = base_line
            out.append(h)
    return out


# ── Dependency-only GPU triggers ────────────────────────────────────────────
# Some deps imply GPU even without an explicit call site in the source
# we sampled (the model loader is usually one import the megapattern
# might miss if it's in a separate util file the 200-line grep cap
# trimmed).  Drop them straight into the result via `service.dependencies`.

_GPU_DEPS: frozenset[str] = frozenset({
    "torch", "torchvision", "tensorflow", "tensorflow-gpu",
    "cupy", "cupy-cuda12x", "cupy-cuda11x",
    "jax", "jaxlib",
    "onnxruntime-gpu", "onnxruntime-directml",
    "vllm", "bitsandbytes", "transformers", "diffusers",
    "accelerate", "deepspeed", "peft", "trl",
    "xformers", "flash-attn", "triton",
})


def _has_gpu_dep(service: ServiceInfo) -> bool:
    deps = service.dependencies or {}
    lowered = {k.lower() for k in deps}
    return bool(lowered & _GPU_DEPS)


# ── File-path → service-name filter ──────────────────────────────────────────

def hits_for_service(hits: list[SignalHit],
                     service: ServiceInfo) -> list[SignalHit]:
    path = (service.path or "").replace("\\", "/").strip("/")
    if not path or path == ".":
        return list(hits)
    prefix = path + "/"
    return [h for h in hits if h.file.replace("\\", "/").lstrip("/").startswith(prefix)]


# ── Main entry point ─────────────────────────────────────────────────────────

# Kinds whose presence drives long-lived connection handling.
_LONG_LIVED_KINDS = {"websocket", "sse", "grpc_stream"}


def resolve(service: ServiceInfo, hits: list[SignalHit]) -> RuntimeSignals:
    """Roll up signal hits + dependency presence + the already-decided
    ServiceKind into a RuntimeSignals object."""
    by_kind: dict[str, list[SignalHit]] = {}
    for h in hits:
        by_kind.setdefault(h.kind, []).append(h)

    needs_gpu = bool(by_kind.get("gpu") or by_kind.get("huggingface_model")
                     or _has_gpu_dep(service))
    long_lived = any(k in by_kind for k in _LONG_LIVED_KINDS)

    # HuggingFace model identifiers are surfaced as model_files so the
    # operator can see exactly what the service will pull at runtime —
    # the iac_generator can use this to provision storage / image-size
    # accordingly.
    model_files: list[str] = sorted({
        h.detail for h in by_kind.get("huggingface_model", []) if h.detail
    })

    # spot eligibility — purely a function of kind here.  WORKER could
    # also be spot-eligible but only when the queue protocol tolerates
    # redelivery, which we don't yet detect.
    spot_eligible = service.kind in {ServiceKind.CRON_JOB, ServiceKind.BATCH_JOB}

    return RuntimeSignals(
        needs_gpu=needs_gpu,
        gpu_kind="",                       # left for follow-up extractor
        long_lived_connections=long_lived,
        sticky_sessions=long_lived,        # stickiness follows long-lived by default
        egress_heavy=False,                # not detected statically yet
        spot_eligible=spot_eligible,
        model_files=model_files,
    )
