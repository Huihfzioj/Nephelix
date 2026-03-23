import asyncio
from backend.orchestrator.pipeline.graph import build_pipeline
from backend.shared.schemas.pipeline_state import (
    PipelineState,
    PipelineConfig,
    CloudProvider
)
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s | %(name)s | %(message)s"
)


def print_result(label: str, result: dict):
    print(f"\n{'='*60}")
    print(f"  {label}")
    print(f"{'='*60}")
    print(f"  Status : {result.get('status', 'unknown')}")
    if result.get("error"):
        print(f"  Error  : {result['error']}")
    print(f"  Logs:")
    for log in result.get("logs", []):
        icon = {"completed": "✓", "failed": "✗", "skipped": "~"}.get(log.status, "?")
        print(f"    {icon} [{log.agent}] {log.status} ({log.duration_s}s)")
        if log.message and log.status in ("failed", "skipped"):
            print(f"        → {log.message}")


async def save_graph_image(pipeline):
    png_bytes = pipeline.get_graph().draw_mermaid_png()
    with open("pipeline_graph.png", "wb") as f:
        f.write(png_bytes)
    print("Graph image saved → pipeline_graph.png\n")


async def main():
    pipeline = build_pipeline()
    await save_graph_image(pipeline)

if __name__ == "__main__":
    asyncio.run(main())