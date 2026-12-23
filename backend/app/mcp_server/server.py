from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    ArenaSeason,
    MarketCache,
    Monitor,
    OrderAuditLog,
    ScheduledWakeup,
    WhitelistInstrument,
    utcnow,
)
from app.db.session import get_db
from app.rate_limiter.admission import AdmissionController
from app.t212_guard.guard import T212Guard

router = APIRouter(prefix="/api/mcp", tags=["mcp"])

_admission = AdmissionController()
_guard = T212Guard()


def _mcp_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().app_secret, salt="vta-mcp-run-token-v1")


def issue_scoped_mcp_token(user_id: str, season_id: str, run_id: str, dry_run: bool = False) -> str:
    return _mcp_serializer().dumps(
        {"user_id": user_id, "season_id": season_id, "run_id": run_id, "dry_run": dry_run}
    )


def verify_scoped_mcp_token(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing scoped MCP Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        return _mcp_serializer().loads(token, max_age=600)  # 10 min per-run TTL
    except BadSignature as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired scoped MCP token") from exc


class McpToolCallRequest(BaseModel):
    tool: str
    arguments: dict[str, Any] = {}


@router.post("/call")
async def call_mcp_tool(
    req: McpToolCallRequest,
    scope: dict[str, Any] = Depends(verify_scoped_mcp_token),
    db: AsyncSession = Depends(get_db),
):
    """Scoped MCP tool dispatcher — identity ALWAYS comes from the signed run token."""
    user_id = str(scope["user_id"])
    season_id = str(scope["season_id"])
    run_id = str(scope["run_id"])
    dry_run = bool(scope.get("dry_run", False))
    args = req.arguments or {}

    if req.tool == "get_system_budgets":
        return {"ok": True, "data": await _admission.get_budget_overview(db, user_id)}

    if req.tool == "get_market_snapshot":
        tickers = args.get("tickers") or []
        q = select(MarketCache)
        if tickers:
            q = q.where(MarketCache.yf_ticker.in_(tickers))
        res = await db.execute(q)
        rows = [
            {
                "yf_ticker": r.yf_ticker,
                "price": str(r.price),
                "prev_close": str(r.prev_close) if r.prev_close is not None else None,
                "currency": r.currency,
                "rsi_14": str(r.rsi_14) if r.rsi_14 is not None else None,
                "atr_14": str(r.atr_14) if r.atr_14 is not None else None,
                "sma_20": str(r.sma_20) if r.sma_20 is not None else None,
                "sma_50": str(r.sma_50) if r.sma_50 is not None else None,
                "news": r.sanitized_news_json or [],
                "fetched_at": r.fetched_at.isoformat(),
            }
            for r in res.scalars().all()
        ]
        return {"ok": True, "data": rows}

    if req.tool == "list_my_monitors":
        res = await db.execute(
            select(Monitor).where(
                Monitor.user_id == user_id,
                Monitor.season_id == season_id,
                Monitor.is_active.is_(True),
            )
        )
        return {
            "ok": True,
            "data": [
                {
                    "id": m.id,
                    "t212_ticker": m.t212_ticker,
                    "yf_ticker": m.yf_ticker,
                    "condition": m.condition,
                    "threshold": str(m.threshold),
                    "poll_tier": m.poll_tier,
                    "cooldown_minutes": m.cooldown_minutes,
                    "expires_at": m.expires_at.isoformat(),
                    "reason": m.reason,
                }
                for m in res.scalars().all()
            ],
        }

    if req.tool == "delete_monitor":
        monitor_id = str(args.get("monitor_id", ""))
        if dry_run:
            return {"ok": True, "dry_run": True, "deleted": monitor_id}
        res = await db.execute(
            select(Monitor).where(
                Monitor.id == monitor_id,
                Monitor.user_id == user_id,
                Monitor.season_id == season_id,
            )
        )
        mon = res.scalar_one_or_none()
        if mon is None:
            return {"ok": False, "error_code": "404", "detail": "Monitor not found"}
        mon.is_active = False
        await db.commit()
        return {"ok": True, "deleted": monitor_id}

    if req.tool == "upsert_price_monitor":
        yf_ticker = str(args.get("ticker", ""))
        condition = str(args.get("condition", "price_below"))
        threshold = Decimal(str(args.get("threshold", "0")))
        poll_tier = str(args.get("poll_tier", "normal"))
        cooldown = int(args.get("cooldown_minutes", 60))
        expires_h = int(args.get("expires_in_hours", 48))
        reason = str(args.get("reason", ""))

        adm = await _admission.check_monitor_admission(db, user_id, yf_ticker, poll_tier)
        if not adm.allowed:
            db.add(
                OrderAuditLog(
                    user_id=user_id,
                    season_id=season_id,
                    action="MONITOR",
                    t212_ticker=yf_ticker,
                    status_code=adm.error_code or "RATE_LIMIT_BUDGET_EXCEEDED",
                    detail=adm.detail,
                )
            )
            await db.commit()
            return {
                "ok": False,
                "error_code": adm.error_code,
                "detail": adm.detail,
                "current_slots": adm.current_slots,
            }

        if dry_run:
            return {"ok": True, "dry_run": True, "monitor": args}

        wl_res = await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season_id,
                WhitelistInstrument.yf_ticker == yf_ticker,
            )
        )
        wl = wl_res.scalar_one_or_none()
        t212_ticker = wl.t212_ticker if wl else yf_ticker

        mon = Monitor(
            user_id=user_id,
            season_id=season_id,
            t212_ticker=t212_ticker,
            yf_ticker=yf_ticker,
            condition=condition,
            threshold=threshold,
            poll_tier=poll_tier,
            cooldown_minutes=max(5, cooldown),
            expires_at=utcnow() + timedelta(hours=max(1, min(expires_h, 720))),
            reason=reason,
        )
        db.add(mon)
        await db.commit()
        return {"ok": True, "monitor_id": mon.id}

    if req.tool == "schedule_agent_wakeup":
        adm = await _admission.check_wakeup_admission(db, user_id)
        if not adm.allowed:
            return {
                "ok": False,
                "error_code": adm.error_code,
                "detail": adm.detail,
                "current_slots": adm.current_slots,
            }
        if dry_run:
            return {"ok": True, "dry_run": True, "wakeup": args}
        from datetime import datetime, timezone

        run_at = datetime.fromisoformat(str(args["run_at_utc"]).replace("Z", "+00:00"))
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=timezone.utc)
        wu = ScheduledWakeup(
            user_id=user_id,
            season_id=season_id,
            run_at_utc=run_at,
            recurrence=args.get("recurrence"),
            priority=str(args.get("priority", "routine")),
            context_note=str(args.get("context_note", "")),
        )
        db.add(wu)
        await db.commit()
        return {"ok": True, "wakeup_id": wu.id}

    if req.tool == "buy_czk":
        if dry_run:
            return {"ok": True, "dry_run": True, "simulated_buy": args}
        res = await _guard.buy_czk(
            db=db,
            season_id=season_id,
            t212_ticker=str(args["ticker"]),
            amount_czk=Decimal(str(args["amount_czk"])),
            client_cycle_id=f"{run_id}-buy-{args['ticker']}",
            stop_loss=Decimal(str(args["stop_loss"])) if args.get("stop_loss") else None,
            take_profit=Decimal(str(args["take_profit"])) if args.get("take_profit") else None,
            thesis_id=args.get("thesis_id"),
        )
        return {"ok": res.ok, "status_code": res.status_code, "detail": res.detail, "order_id": res.order_id}

    if req.tool == "sell_shares":
        if dry_run:
            return {"ok": True, "dry_run": True, "simulated_sell": args}
        res = await _guard.sell_shares(
            db=db,
            season_id=season_id,
            t212_ticker=str(args["ticker"]),
            quantity=Decimal(str(args["quantity"])),
            client_cycle_id=f"{run_id}-sell-{args['ticker']}-{uuid.uuid4().hex[:6]}",
            reason=str(args.get("reason", "")),
        )
        return {"ok": res.ok, "status_code": res.status_code, "detail": res.detail, "order_id": res.order_id}

    raise HTTPException(status_code=400, detail=f"Unknown MCP tool: {req.tool}")
