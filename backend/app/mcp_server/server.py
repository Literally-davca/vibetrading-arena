from __future__ import annotations

import hashlib
import logging
import time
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
    PendingOrder,
    ScheduledWakeup,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.db.session import get_db
from app.observability import log_event
from app.rate_limiter.admission import AdmissionController
from app.t212_guard.guard import T212Guard
from app.ticker_policy import (
    add_blacklist_entry,
    add_tracked_ticker,
    blacklist_keys,
    season_blacklist,
)

router = APIRouter(prefix="/api/mcp", tags=["mcp"])
logger = logging.getLogger(__name__)

_admission = AdmissionController()
_guard = T212Guard()

# Agent-settable monitor conditions. auto_sl/auto_tp are deterministic
# guard monitors: the agent may neither create nor delete them.
_AGENT_MONITOR_CONDITIONS = frozenset({"price_above", "price_below"})
_AUTO_MONITOR_CONDITIONS = frozenset({"auto_sl", "auto_tp"})
# Without an agent-supplied idempotency key, identical MCP sells inside
# this window are treated as one request (retry-safe).
_SELL_IDEMPOTENCY_WINDOW_SECONDS = 600


def _sell_client_cycle_id(season_id: str, ticker: str, quantity: Decimal, args: dict[str, Any]) -> str:
    """Deterministic client_cycle_id for an MCP sell.

    Derived from season + ticker + quantity + the agent's idempotency
    key (``idempotency_key`` / ``client_cycle_id`` argument) when one
    is supplied; otherwise from the same parameters plus a coarse time
    window, so an immediate retry of the same request maps to the
    same pending order instead of selling twice.
    """
    key = str(args.get("idempotency_key") or args.get("client_cycle_id") or "").strip()
    qty = format(quantity.normalize(), "f") if quantity else "0"
    if key:
        material = f"mcp-sell|{season_id}|{ticker}|{qty}|key:{key}"
    else:
        window = int(utcnow().timestamp()) // _SELL_IDEMPOTENCY_WINDOW_SECONDS
        material = f"mcp-sell|{season_id}|{ticker}|{qty}|window:{window}"
    return "mcp-sell-" + hashlib.sha256(material.encode()).hexdigest()[:40]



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
    started = time.monotonic()
    log_event(
        logger,
        "MCP_TOOL_STARTED",
        tool=req.tool,
        run_id=scope.get("run_id"),
        season_id=scope.get("season_id"),
        user_id=scope.get("user_id"),
        dry_run=bool(scope.get("dry_run", False)),
        argument_keys=sorted((req.arguments or {}).keys()),
    )
    try:
        result = await _call_mcp_tool(req, scope, db)
    except Exception as exc:
        log_event(
            logger,
            "MCP_TOOL_FINISHED",
            "error",
            tool=req.tool,
            run_id=scope.get("run_id"),
            season_id=scope.get("season_id"),
            user_id=scope.get("user_id"),
            dry_run=bool(scope.get("dry_run", False)),
            duration_ms=round((time.monotonic() - started) * 1000),
            error_type=type(exc).__name__,
            detail=str(exc),
        )
        raise
    ok = result.get("ok", True) if isinstance(result, dict) else True
    log_event(
        logger,
        "MCP_TOOL_FINISHED",
        "ok" if ok else "warning",
        tool=req.tool,
        run_id=scope.get("run_id"),
        season_id=scope.get("season_id"),
        user_id=scope.get("user_id"),
        dry_run=bool(scope.get("dry_run", False)),
        duration_ms=round((time.monotonic() - started) * 1000),
        error_code=result.get("error_code") if isinstance(result, dict) else None,
        detail=result.get("detail") if isinstance(result, dict) and not ok else None,
    )
    return result


async def _call_mcp_tool(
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
        _bl_t212, _bl_yf = blacklist_keys(await season_blacklist(db, season_id))
        _held_yf = {
            t for t in (
                await db.execute(
                    select(VirtualPosition.yf_ticker).where(
                        VirtualPosition.season_id == season_id,
                        VirtualPosition.quantity > 0,
                    )
                )
            ).scalars().all() if t
        }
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
            if r.yf_ticker.upper() not in _bl_yf or r.yf_ticker in _held_yf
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
        if mon.condition in _AUTO_MONITOR_CONDITIONS:
            # Deterministic SL/TP protection is owned by the guard; the
            # agent must not be able to strip it from an open position.
            return {
                "ok": False,
                "error_code": "403",
                "detail": f"Monitor {monitor_id} is a guard-owned {mon.condition} monitor and cannot be deleted by the agent",
            }
        if dry_run:
            return {"ok": True, "dry_run": True, "deleted": monitor_id}
        mon.is_active = False
        await db.commit()
        return {"ok": True, "deleted": monitor_id}

    if req.tool == "upsert_price_monitor":
        yf_ticker = str(args.get("ticker", ""))
        condition = str(args.get("condition", "price_below"))
        poll_tier = str(args.get("poll_tier", "normal"))
        reason = str(args.get("reason", ""))
        try:
            threshold = Decimal(str(args.get("threshold", "0")))
            cooldown = int(args.get("cooldown_minutes", 60))
            expires_h = int(args.get("expires_in_hours", 48))
        except (ArithmeticError, TypeError, ValueError):
            return {"ok": False, "error_code": "400", "detail": "threshold/cooldown_minutes/expires_in_hours must be numeric"}

        if condition not in _AGENT_MONITOR_CONDITIONS:
            return {
                "ok": False,
                "error_code": "400",
                "detail": f"condition must be one of {sorted(_AGENT_MONITOR_CONDITIONS)} (auto_sl/auto_tp are guard-owned)",
            }
        if threshold <= 0:
            return {"ok": False, "error_code": "400", "detail": "threshold must be > 0"}
        if poll_tier not in ("fast", "normal", "slow"):
            return {"ok": False, "error_code": "400", "detail": "poll_tier must be fast|normal|slow"}

        # Ticker must be tracked by the arena and not blacklisted.
        wl_res = await db.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season_id)
        )
        wl = next(
            (w for w in wl_res.scalars().all() if yf_ticker in (w.yf_ticker, w.t212_ticker)),
            None,
        )
        if wl is None:
            return {
                "ok": False,
                "error_code": "403",
                "detail": f"Ticker {yf_ticker} aréna nesleduje; přidej ho přes track_ticker",
            }
        _bl_t212, _bl_yf = blacklist_keys(await season_blacklist(db, season_id))
        if wl.t212_ticker in _bl_t212 or wl.yf_ticker.upper() in _bl_yf:
            return {
                "ok": False,
                "error_code": "403",
                "detail": f"Ticker {yf_ticker} je na blacklistu arény; sledování je zakázané",
            }
        yf_ticker = wl.yf_ticker

        mon = Monitor(
            user_id=user_id,
            season_id=season_id,
            t212_ticker=wl.t212_ticker,
            yf_ticker=yf_ticker,
            condition=condition,
            threshold=threshold,
            poll_tier=poll_tier,
            cooldown_minutes=max(5, cooldown),
            expires_at=utcnow() + timedelta(hours=max(1, min(expires_h, 720))),
            reason=reason,
        )
        # Atomic check+insert (no TOCTOU); dry-run only checks.
        adm = (
            await _admission.check_monitor_admission(db, user_id, yf_ticker, poll_tier)
            if dry_run
            else await _admission.reserve_monitor(db, mon)
        )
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

        await db.commit()
        return {"ok": True, "monitor_id": mon.id}

    if req.tool == "schedule_agent_wakeup":
        from datetime import datetime, timezone

        try:
            run_at = datetime.fromisoformat(str(args["run_at_utc"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error_code": "400", "detail": "run_at_utc must be an ISO-8601 datetime"}
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=timezone.utc)
        focus = str(
            args.get("focus")
            or args.get("check_focus")
            or args.get("purpose")
            or args.get("objective")
            or args.get("reason")
            or ""
        ).strip()[:1000]
        priority = str(args.get("priority", "routine")).strip().lower()
        if priority not in ("routine", "critical"):
            priority = "routine"
        wu = ScheduledWakeup(
            user_id=user_id,
            season_id=season_id,
            run_at_utc=run_at,
            recurrence=args.get("recurrence"),
            priority=priority,
            focus=focus,
            context_note=str(args.get("context_note", ""))[:2000],
        )
        adm = (
            await _admission.check_wakeup_admission(db, user_id)
            if dry_run
            else await _admission.reserve_wakeup(db, wu)
        )
        if not adm.allowed:
            return {
                "ok": False,
                "error_code": adm.error_code,
                "detail": adm.detail,
                "current_slots": adm.current_slots,
            }
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "wakeup": {**args, "focus": focus, "priority": priority},
            }
        await db.commit()
        log_event(
            logger,
            "WAKEUP_SCHEDULED",
            tool="schedule_agent_wakeup",
            wakeup_id=wu.id,
            run_id=run_id,
            season_id=season_id,
            user_id=user_id,
            run_at_utc=run_at.isoformat(),
            priority=priority,
            focus=focus or None,
        )
        return {
            "ok": True,
            "wakeup_id": wu.id,
            "run_at_utc": run_at.isoformat(),
            "focus": focus,
        }

    if req.tool in ("track_ticker", "add_blacklist", "list_tracked_and_blacklist"):
        season = (
            await db.execute(select(ArenaSeason).where(ArenaSeason.id == season_id))
        ).scalar_one_or_none()
        if season is None:
            return {"ok": False, "error_code": "404", "detail": "Season not found"}
        if req.tool == "list_tracked_and_blacklist":
            tracked = (
                await db.execute(
                    select(WhitelistInstrument).where(
                        WhitelistInstrument.season_id == season_id
                    )
                )
            ).scalars().all()
            entries = await season_blacklist(db, season_id)
            return {"ok": True, "data": {
                "tracked": [
                    {"t212_ticker": w.t212_ticker, "yf_ticker": w.yf_ticker,
                     "added_by": getattr(w, "added_by", "user")}
                    for w in tracked
                ],
                "blacklist": [
                    {"t212_ticker": e.t212_ticker, "yf_ticker": e.yf_ticker,
                     "reason": e.reason, "added_by": e.added_by}
                    for e in entries
                ],
            }}
        ticker = str(args.get("ticker") or args.get("t212_ticker") or args.get("yf_ticker") or "")
        reason = str(args.get("reason") or "")
        if dry_run:
            return {"ok": True, "dry_run": True, "tool": req.tool, "ticker": ticker}
        if req.tool == "track_ticker":
            result = await add_tracked_ticker(
                db, season, ticker, added_by="agent", reason=reason
            )
        else:
            # Agent may only ADD to the blacklist, with a reason. There is
            # deliberately no remove_blacklist tool.
            result = await add_blacklist_entry(
                db, season, ticker, reason=reason, added_by="agent"
            )
        if result.ok:
            await db.commit()
        else:
            await db.rollback()
        return {"ok": result.ok, **result.as_dict()}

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
        ticker = str(args["ticker"])
        quantity = Decimal(str(args["quantity"]))
        client_cycle_id = _sell_client_cycle_id(season_id, ticker, quantity, args)
        res = await _guard.sell_shares(
            db=db,
            season_id=season_id,
            t212_ticker=ticker,
            quantity=quantity,
            client_cycle_id=client_cycle_id,
            reason=str(args.get("reason", "")),
        )
        if res.status_code == "409_IDEMPOTENT":
            # Retry of the same request: hand back the existing order
            # instead of selling a second time.
            existing = (
                await db.execute(
                    select(PendingOrder).where(PendingOrder.client_cycle_id == client_cycle_id)
                )
            ).scalar_one_or_none()
            return {
                "ok": res.ok,
                "status_code": res.status_code,
                "detail": res.detail,
                "order_id": existing.id if existing is not None else res.order_id,
                "order_status": existing.status if existing is not None else None,
                "idempotent_replay": True,
            }
        return {"ok": res.ok, "status_code": res.status_code, "detail": res.detail, "order_id": res.order_id}

    raise HTTPException(status_code=400, detail=f"Unknown MCP tool: {req.tool}")
