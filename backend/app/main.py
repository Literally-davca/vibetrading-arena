from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.api.routes import router as arena_router
from app.auth.oidc import router as auth_router
from app.config import get_settings
from app.db.session import get_session_factory
from app.market_data.worker import get_market_worker_health
from app.mcp_server.server import router as mcp_router
from app.scheduler.engine import arena_scheduler, get_scheduler_health


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Trigger fail-fast security validation immediately on startup
    settings = get_settings()
    if settings.app_env != "test":
        await arena_scheduler.start()
    yield
    if settings.app_env != "test":
        await arena_scheduler.stop_async()


app = FastAPI(
    title="VibeTrading Arena API",
    version="0.1.0",
    lifespan=lifespan,
)

settings = get_settings()
cors_origins = [
    origin
    for origin in [settings.frontend_url.rstrip("/"), "http://localhost:5173", "http://localhost:8080"]
    if origin
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(arena_router)
app.include_router(mcp_router)


@app.get("/health")
async def health():
    db_ok = False
    try:
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(text("SELECT 1"))
            db_ok = True
    except Exception:
        db_ok = False

    return {
        "status": "ok" if db_ok else "degraded",
        "database": db_ok,
        "market_worker": get_market_worker_health(),
        "scheduler": get_scheduler_health(),
    }


@app.websocket("/ws/hud")
async def ws_hud(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_json({"type": "pong", "scheduler": get_scheduler_health()})
    except WebSocketDisconnect:
        pass
