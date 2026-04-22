# backend/api/main.py

import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from backend.api.db.session import init_db
from backend.api.routers.pipeline import router as pipeline_router
from backend.api.routers.policies import router as policies_router

logger_config = {
    "level": "INFO",
    "format": "%(asctime)s [%(name)s] %(levelname)s — %(message)s",
}

# ── Configure logging ──────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s — %(message)s"
)

app = FastAPI(title="Nephelix", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Include routers ───────────────────────────────────────────────────────────

app.include_router(pipeline_router)
app.include_router(policies_router)

try:
    init_db()
except Exception as e:
    print(f"[Warning] Database initialization failed: {e}")
    print("Please ensure MySQL is running and .env is configured correctly.")


# ── Health check ──────────────────────────────────────────────────────────────

@app.get("/api/v1/health")
async def health():
    return {"status": "ok", "service": "nephelix"}