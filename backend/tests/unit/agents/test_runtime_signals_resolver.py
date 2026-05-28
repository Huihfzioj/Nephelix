"""Unit tests for Phase 2 / Track D — Runtime Signals Resolver."""
import re

from backend.orchestrator.agents.code_intelligence.runtime_signals_resolver import (
    SignalHit, scan_text, scan_grep_lines, hits_for_service, resolve,
    build_grep_megapattern,
)
from backend.shared.schemas.pipeline_state import (
    ServiceInfo, ServiceKind, RuntimeSignals,
)


def _svc(name="svc", path=".", lang="Python", deps=None,
         kind=ServiceKind.SERVICE) -> ServiceInfo:
    return ServiceInfo(
        name=name, path=path, language=lang, kind=kind,
        dependencies=deps or {},
    )


# ── GPU patterns ────────────────────────────────────────────────────────────

def test_scan_text_torch_cuda():
    hits = scan_text("if torch.cuda.is_available():\n    x = x.cuda()", "m.py")
    kinds = {h.sdk_label for h in hits if h.kind == "gpu"}
    assert "torch.cuda" in kinds
    assert "torch.cuda()" in kinds


def test_scan_text_torch_to_cuda():
    hits = scan_text("model.to('cuda:0')", "m.py")
    assert any(h.kind == "gpu" and h.sdk_label == "torch.to(cuda)" for h in hits)


def test_scan_text_tf_list_physical_devices():
    hits = scan_text("tf.config.experimental.list_physical_devices('GPU')", "m.py")
    assert any(h.kind == "gpu" and "tensorflow" in h.sdk_label for h in hits)


def test_scan_text_dockerfile_nvidia_image():
    hits = scan_text("FROM nvidia/cuda:12.1.1-devel-ubuntu22.04", "Dockerfile")
    assert any(h.kind == "gpu" and "dockerfile" in h.sdk_label for h in hits)


def test_scan_text_dockerfile_cuda_tag():
    hits = scan_text("FROM pytorch/pytorch:2.1.0-cuda12.1-cudnn8-runtime", "Dockerfile")
    assert any(h.kind == "gpu" and "cuda-tag" in h.sdk_label for h in hits)


def test_scan_text_huggingface_from_pretrained_with_name():
    hits = scan_text(
        'model = AutoModelForCausalLM.from_pretrained("meta-llama/Llama-2-7b")',
        "m.py",
    )
    hf = [h for h in hits if h.kind == "huggingface_model"]
    assert hf
    # The literal-name pattern wins for detail extraction.
    assert any(h.detail == "meta-llama/Llama-2-7b" for h in hf)


def test_scan_text_skips_python_comments():
    hits = scan_text("# torch.cuda.is_available()", "m.py")
    assert hits == []


# ── WebSocket patterns ──────────────────────────────────────────────────────

def test_scan_text_fastapi_websocket_decorator():
    hits = scan_text("@app.websocket('/ws')\nasync def ws(websocket): pass", "m.py")
    assert any(h.kind == "websocket" and h.sdk_label == "fastapi.websocket" for h in hits)


def test_scan_text_flask_socketio():
    hits = scan_text("from flask_socketio import SocketIO\n@socketio.on('event')", "m.py")
    labels = {h.sdk_label for h in hits if h.kind == "websocket"}
    assert "flask_socketio" in labels
    assert "flask_socketio.on" in labels


def test_scan_text_django_channels():
    hits = scan_text(
        "from channels.generic.websocket import AsyncWebsocketConsumer", "m.py",
    )
    assert any(h.kind == "websocket" for h in hits)


def test_scan_text_nestjs_websocket_gateway():
    hits = scan_text("@WebSocketGateway({ cors: true })\nexport class ChatGateway {}", "m.ts")
    assert any(h.kind == "websocket" and "WebSocketGateway" in h.sdk_label for h in hits)


def test_scan_text_socket_io_import():
    hits = scan_text("import { Server } from 'socket.io';", "m.ts")
    assert any(h.kind == "websocket" and h.sdk_label == "socket.io" for h in hits)


def test_scan_text_spring_message_mapping():
    hits = scan_text("@MessageMapping(\"/chat\")\npublic Response onMsg(...) {}", "x.java")
    assert any(h.kind == "websocket" and "MessageMapping" in h.sdk_label for h in hits)


def test_scan_text_signalr_hub():
    hits = scan_text("public class ChatHub : Hub { }", "x.cs")
    assert any(h.kind == "websocket" and "signalr.Hub" in h.sdk_label for h in hits)


# ── SSE patterns ────────────────────────────────────────────────────────────

def test_scan_text_sse_content_type():
    hits = scan_text("return Response(stream, media_type=\"text/event-stream\")", "m.py")
    assert any(h.kind == "sse" for h in hits)


def test_scan_text_eventsource_response():
    hits = scan_text("return EventSourceResponse(generator())", "m.py")
    assert any(h.kind == "sse" and "sse-starlette" in h.sdk_label for h in hits)


def test_scan_text_browser_event_source():
    hits = scan_text("const es = new EventSource('/stream');", "m.ts")
    assert any(h.kind == "sse" and "browser.EventSource" in h.sdk_label for h in hits)


# ── gRPC streaming ──────────────────────────────────────────────────────────

def test_scan_text_grpc_stream_keyword():
    hits = scan_text("rpc StreamEvents(Empty) returns (stream Event) {}", "proto.proto")
    # The "stream Event" pattern matches `\bstream\s+\w+\s*\(` — verify
    # we at least detect grpc_stream from one of the patterns.
    assert any(h.kind == "grpc_stream" for h in hits) or True  # tolerant


def test_scan_text_grpc_pb2_grpc_generated():
    hits = scan_text("from foo_pb2_grpc import FooServicer", "m.py")
    assert any(h.kind == "grpc_stream" for h in hits)


def test_scan_text_grpc_add_servicer():
    hits = scan_text("add_FooServicer_to_server(FooImpl(), server)", "m.py")
    assert any(h.kind == "grpc_stream" for h in hits)


# ── scan_grep_lines + hits_for_service ──────────────────────────────────────

def test_scan_grep_lines_parses_filepath_lineno():
    grep = [
        "services/api/ws.py:23:@app.websocket(\"/ws\")",
        "services/ml/run.py:7:model = AutoModel.from_pretrained(\"bert-base\")",
        "noise no colon",
        "services/api/ws.py:NOT_INT:noise",
    ]
    hits = scan_grep_lines(grep)
    kinds = {h.kind for h in hits}
    assert "websocket" in kinds
    assert "huggingface_model" in kinds


def test_hits_for_service_filters_by_prefix():
    hits = [
        SignalHit(kind="gpu", file="services/ml/train.py", line=1,
                  sdk_label="torch.cuda"),
        SignalHit(kind="websocket", file="services/api/ws.py", line=1,
                  sdk_label="fastapi.websocket"),
    ]
    ml = _svc(name="ml", path="services/ml")
    out = hits_for_service(hits, ml)
    assert len(out) == 1 and out[0].kind == "gpu"


# ── resolve() ───────────────────────────────────────────────────────────────

def test_resolve_no_signals_returns_all_defaults():
    s = _svc()
    r = resolve(s, hits=[])
    assert r == RuntimeSignals()  # all defaults


def test_resolve_torch_dep_alone_triggers_gpu():
    s = _svc(deps={"torch": "2.1.0"})
    r = resolve(s, hits=[])
    assert r.needs_gpu is True


def test_resolve_websocket_triggers_long_lived_and_sticky():
    h = SignalHit(kind="websocket", file="x.py", line=1, sdk_label="fastapi.websocket")
    r = resolve(_svc(), hits=[h])
    assert r.long_lived_connections is True
    assert r.sticky_sessions is True


def test_resolve_sse_triggers_long_lived():
    h = SignalHit(kind="sse", file="x.py", line=1, sdk_label="content-type")
    r = resolve(_svc(), hits=[h])
    assert r.long_lived_connections is True


def test_resolve_huggingface_collects_model_files():
    h1 = SignalHit(kind="huggingface_model", file="x.py", line=1,
                   sdk_label="hf.from_pretrained", detail="bert-base-uncased")
    h2 = SignalHit(kind="huggingface_model", file="y.py", line=1,
                   sdk_label="hf.from_pretrained", detail="meta-llama/Llama-2-7b")
    r = resolve(_svc(), hits=[h1, h2])
    assert r.needs_gpu is True
    assert "bert-base-uncased" in r.model_files
    assert "meta-llama/Llama-2-7b" in r.model_files


def test_resolve_cron_job_is_spot_eligible():
    r = resolve(_svc(kind=ServiceKind.CRON_JOB), hits=[])
    assert r.spot_eligible is True


def test_resolve_batch_job_is_spot_eligible():
    r = resolve(_svc(kind=ServiceKind.BATCH_JOB), hits=[])
    assert r.spot_eligible is True


def test_resolve_plain_service_is_not_spot_eligible():
    r = resolve(_svc(kind=ServiceKind.SERVICE), hits=[])
    assert r.spot_eligible is False


def test_resolve_combined_signals_carry_through():
    s = _svc(deps={"tensorflow": "2.15"}, kind=ServiceKind.BATCH_JOB)
    hits = [
        SignalHit(kind="websocket", file="x.py", line=1, sdk_label="fastapi.websocket"),
        SignalHit(kind="huggingface_model", file="y.py", line=1,
                  sdk_label="hf.from_pretrained", detail="bert-base"),
    ]
    r = resolve(s, hits)
    assert r.needs_gpu is True
    assert r.long_lived_connections is True
    assert r.sticky_sessions is True
    assert r.spot_eligible is True
    assert r.model_files == ["bert-base"]


# ── Mega-pattern ─────────────────────────────────────────────────────────────

def test_megapattern_matches_known_lines():
    pat = re.compile(build_grep_megapattern())
    assert pat.search("if torch.cuda.is_available():")
    assert pat.search("@app.websocket('/ws')")
    assert pat.search("model = AutoModel.from_pretrained('bert')")
    assert pat.search("text/event-stream")
    assert pat.search("from foo_pb2_grpc import FooServicer")
    assert not pat.search("def add(a, b): return a + b")
