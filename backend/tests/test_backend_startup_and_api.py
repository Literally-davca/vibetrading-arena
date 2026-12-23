from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base
from app.db.session import get_db
from app.main import app
from app.mcp_server.server import issue_scoped_mcp_token
from app.scheduler.engine import ArenaScheduler, get_scheduler_health


@pytest.mark.asyncio
async def test_scheduler_start_registers_all_three_jobs_and_stops_cleanly():
    sched = ArenaScheduler()
    await sched.start()
    try:
        job_ids = {j.id for j in sched.scheduler.get_jobs()}
        assert job_ids == {"market_monitors", "wakeups_lifecycle", "nightly_eval"}
        assert get_scheduler_health()["running"] is True
    finally:
        await sched.stop_async()
        await asyncio.sleep(0)
    assert get_scheduler_health()["running"] is False


@pytest.mark.asyncio
async def test_full_fastapi_endpoints_and_mcp_and_auth():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. /health
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            assert "scheduler" in r_health.json()

            # 2. /api/auth/me (dev_auth_bypass=true in test env)
            r_me = await client.get("/api/auth/me")
            assert r_me.status_code == 200
            user_id = r_me.json()["id"]

            # 3. Create season with custom duration_days & autopilot
            r_create = await client.post(
                "/api/seasons",
                json={"name": "Smoke Arena", "duration_days": 21, "initial_budget_czk": "1000", "autopilot_enabled": True},
            )
            assert r_create.status_code == 200
            season = r_create.json()
            sid = season["season_id"]
            assert season["duration_days"] == 21
            assert season["autopilot_enabled"] is True

            # 4. New season is seeded with a starter whitelist (an empty one
            # would leave every agent cycle with empty market snapshots);
            # adding a duplicate is a 409, a new instrument succeeds.
            r_wl = await client.get(f"/api/seasons/{sid}/whitelist")
            assert r_wl.status_code == 200
            assert any(w["t212_ticker"] == "AAPL_US_EQ" for w in r_wl.json())
            wl_payload = {
                "t212_ticker": "AAPL_US_EQ",
                "yf_ticker": "AAPL",
                "display_name": "Apple Inc.",
                "currency": "USD",
                "sector": "Technology",
            }
            r_wl_dup = await client.post(f"/api/seasons/{sid}/whitelist", json=wl_payload)
            assert r_wl_dup.status_code == 409
            wl_payload["t212_ticker"] = "TSLA_US_EQ"
            wl_payload["yf_ticker"] = "TSLA"
            wl_payload["display_name"] = "Tesla Inc."
            r_wl1 = await client.post(f"/api/seasons/{sid}/whitelist", json=wl_payload)
            assert r_wl1.status_code == 200

            # 5. Catalog search
            r_cat = await client.get("/api/t212/catalog?q=AAPL")
            assert r_cat.status_code == 200
            assert any(i["t212_ticker"] == "AAPL_US_EQ" for i in r_cat.json())

            # 6. Encrypted credentials & masked status (secret MUST never be leaked)
            secret_val = "sk-or-v1-super-secret-value-12345"
            r_cred = await client.post(
                "/api/settings/credentials",
                json={"provider": "openrouter", "payload": {"api_key": secret_val}},
            )
            assert r_cred.status_code == 200
            r_status = await client.get("/api/settings/credentials/status")
            assert r_status.status_code == 200
            assert r_status.json()["openrouter"]["configured"] is True
            assert secret_val not in r_status.text

            # 7. Quotas & prompts
            r_q = await client.get("/api/settings/quotas")
            assert r_q.status_code == 200
            r_p = await client.get("/api/prompts")
            assert r_p.status_code == 200
            assert any(p["version_tag"] == "v1" for p in r_p.json())

            # 8. Season sub-endpoints + exports
            for ep in ("monitors", "journal", "evaluations"):
                r_sub = await client.get(f"/api/seasons/{sid}/{ep}")
                assert r_sub.status_code == 200

            r_csv = await client.get(f"/api/seasons/{sid}/export?format=csv")
            assert r_csv.status_code == 200
            r_md = await client.get(f"/api/seasons/{sid}/export?format=md")
            assert r_md.status_code == 200

            # 9. Autopilot toggle & Emergency Pause
            assert (await client.post(f"/api/seasons/{sid}/autopilot?enabled=false")).status_code == 200
            assert (await client.post(f"/api/seasons/{sid}/emergency-pause?paused=true")).status_code == 200

            # 10. Scoped MCP endpoint: 401 without token, 200 with valid signed token
            r_mcp_unauth = await client.post("/api/mcp/call", json={"tool": "get_system_budgets"})
            assert r_mcp_unauth.status_code == 401

            tok = issue_scoped_mcp_token(user_id, sid, "run-smoke", dry_run=True)
            r_mcp_ok = await client.post(
                "/api/mcp/call",
                json={"tool": "get_system_budgets"},
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r_mcp_ok.status_code == 200
            assert r_mcp_ok.json()["ok"] is True
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def test_websocket_hud_ping_pong():
    with TestClient(app) as client:
        with client.websocket_connect("/ws/hud") as ws:
            ws.send_text("ping")
            data = ws.receive_json()
            assert data["type"] == "pong"
            assert "scheduler" in data
