from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.routes import router as arena_router
from app.auth.oidc import SESSION_COOKIE, SESSION_MAX_AGE, _serializer
from app.auth.oidc import router as auth_router
from app.config import get_settings
from app.db.models import User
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
# Localhost origins are a development convenience only; in production only the
# configured frontend origin may call the API with credentials.
_cors_candidates = [settings.frontend_url.rstrip("/")]
if settings.app_env != "production":
    _cors_candidates += ["http://localhost:5173", "http://localhost:8080"]
cors_origins = [origin for origin in dict.fromkeys(_cors_candidates) if origin]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'"
        )
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if get_settings().app_env == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response


app.add_middleware(SecurityHeadersMiddleware)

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

    body = {
        "status": "ok" if db_ok else "degraded",
        "database": db_ok,
        "market_worker": get_market_worker_health(),
        "scheduler": get_scheduler_health(),
    }
    # A dead database must fail the health check, not report 200/degraded.
    return JSONResponse(status_code=200 if db_ok else 503, content=body)


async def _ws_authenticated(websocket: WebSocket) -> bool:
    """Same session as the HTTP API: signed vta_session cookie, or the same
    signed token passed as ?token= for non-browser clients."""
    cfg = get_settings()
    raw = websocket.cookies.get(SESSION_COOKIE) or websocket.query_params.get("token")
    if raw:
        try:
            data = _serializer().loads(raw, max_age=SESSION_MAX_AGE)
            user_id = data.get("user_id") if isinstance(data, dict) else None
            if user_id:
                factory = get_session_factory()
                async with factory() as session:
                    res = await session.execute(select(User.id).where(User.id == user_id))
                    if res.scalar_one_or_none() is not None:
                        return True
        except Exception:
            pass
    # Mirror get_current_user: dev bypass only outside production/live.
    return bool(
        cfg.dev_auth_bypass and cfg.app_env in ("development", "test") and cfg.t212_env != "live"
    )


@app.websocket("/ws/hud")
async def ws_hud(websocket: WebSocket):
    if not await _ws_authenticated(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_json({"type": "pong", "scheduler": get_scheduler_health()})
    except WebSocketDisconnect:
        pass
