# backend/api/main.py

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

logger_config = {
    "level": "INFO",
    "format": "%(asctime)s [%(name)s] %(levelname)s — %(message)s",
}

app = FastAPI(title="Helexia", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Include routers ───────────────────────────────────────────────────────────

from backend.api.routers.pipeline import router as pipeline_router

app.include_router(pipeline_router)


# ── Health check ──────────────────────────────────────────────────────────────

@app.get("/api/v1/health")
async def health():
    return {"status": "ok", "service": "helexia"}