from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agy_bridge.bridge import agy_login_manager, get_agy_usage
from app.auth.oidc import get_current_user
from app.db.crypto import encrypt_secret_dict
from app.db.models import (
    AccountMode,
    ArenaSeason,
    EncryptedCredential,
    MarketCache,
    Monitor,
    Notification,
    OrderAuditLog,
    PromptVersion,
    QuotaPolicy,
    ScheduledWakeup,
    SeasonStatus,
    SurvivalJournal,
    ThesisEvaluation,
    TradeThesis,
    User,
    VirtualCashBalance,
    WhitelistInstrument,
    utcnow,
)
from app.db.session import get_db
from app.evaluator.nightly import (
    export_season_report_csv,
    export_season_report_markdown,
    generate_post_mortem_lessons,
)
from app.evaluator.replay import run_historical_replay
from app.market_data.worker import fetch_and_cache_batch
from app.prompts.builder import ensure_default_prompt_version
from app.rate_limiter.admission import AdmissionController
from app.scheduler.engine import build_season_hud, run_agent_cycle
from app.t212_guard.catalog import search_t212_catalog, sync_t212_catalog, sync_t212_exchanges
from app.t212_guard.guard import T212Guard
from app.t212_guard.reconciler import check_live_position_discrepancies, reconcile_pending_orders

router = APIRouter(prefix="/api", tags=["arena"])


class CreateSeasonRequest(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    mode: AccountMode = AccountMode.VIRTUAL_OVERRIDE
    duration_days: int = Field(default=30, ge=1, le=365)
    autopilot_enabled: bool = True
    autopilot_reset_cash_on_paper: bool = False
    initial_budget_czk: Decimal = Field(default=Decimal("1000.00"), gt=0)
    target_benchmark: str = "^GSPC"
    target_min_return_pct: Decimal = Decimal("2.0")
    max_drawdown_pct: Decimal = Decimal("15.0")
    max_position_pct: Decimal = Decimal("50.0")
    max_sector_pct: Decimal = Decimal("60.0")
    max_currency_pct: Decimal = Decimal("80.0")
    max_risk_per_trade_pct: Decimal = Decimal("3.0")
    min_trade_czk: Decimal = Decimal("100.0")
    max_trades_per_day: int = 2
    keep_native_currency_on_sell: bool = True
    rss_feeds: list[str] = Field(default_factory=list)


class WhitelistAddRequest(BaseModel):
    t212_ticker: str
    yf_ticker: str
    display_name: str = ""
    currency: str = "USD"
    sector: str = "Unknown"
    quantity_precision: int = 6
    unlocked_user_shares: Decimal = Decimal("0")


class CredentialUpsertRequest(BaseModel):
    provider: str  # t212_demo | t212_live | openrouter | discord | telegram
    payload: dict[str, Any]


class QuotaPolicyUpdateRequest(BaseModel):
    floor_5h_pct: Decimal = Decimal("40.0")
    floor_weekly_pct: Decimal = Decimal("30.0")
    bot_cap_5h_pct: Decimal = Decimal("25.0")
    bot_cap_weekly_pct: Decimal = Decimal("35.0")
    openrouter_daily_limit: int = 50
    openrouter_urgent_reserve: int = 10
    critical_fallback_mode: str = "FALLBACK"


class AgyCodeSubmitRequest(BaseModel):
    code: str


class PromptVersionCreateRequest(BaseModel):
    version_tag: str = Field(min_length=2, max_length=64)
    system_prompt: str = Field(min_length=10)
    bootstrap_prompt: str = Field(min_length=10)
    devil_advocate_prompt: str = Field(min_length=10)


class ReplayRequest(BaseModel):
    yf_ticker: str
    lookback_days: int = Field(default=30, ge=7, le=180)
    max_llm_calls: int = Field(default=5, ge=1, le=15)
    prompt_version_tag: str | None = None


async def _get_user_season(db: AsyncSession, user: User, season_id: str) -> ArenaSeason:
    res = await db.execute(
        select(ArenaSeason).where(ArenaSeason.id == season_id, ArenaSeason.user_id == user.id)
    )
    season = res.scalar_one_or_none()
    if season is None:
        raise HTTPException(status_code=404, detail="Season not found")
    return season


@router.get("/seasons")
async def list_seasons(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(ArenaSeason)
        .where(ArenaSeason.user_id == user.id)
        .order_by(desc(ArenaSeason.created_at))
    )
    seasons = res.scalars().all()
    return [await build_season_hud(db, s) for s in seasons]


@router.post("/seasons")
async def create_season(
    req: CreateSeasonRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    pv = await ensure_default_prompt_version(db)
    now = utcnow()
    season = ArenaSeason(
        user_id=user.id,
        name=req.name,
        season_number=1,
        mode=req.mode.value,
        autopilot_enabled=req.autopilot_enabled,
        autopilot_reset_cash_on_paper=req.autopilot_reset_cash_on_paper,
        duration_days=req.duration_days,
        started_at=now,
        ends_at=now + timedelta(days=req.duration_days),
        initial_budget_czk=req.initial_budget_czk,
        target_benchmark=req.target_benchmark,
        target_min_return_pct=req.target_min_return_pct,
        max_drawdown_pct=req.max_drawdown_pct,
        max_position_pct=req.max_position_pct,
        max_sector_pct=req.max_sector_pct,
        max_currency_pct=req.max_currency_pct,
        max_risk_per_trade_pct=req.max_risk_per_trade_pct,
        min_trade_czk=req.min_trade_czk,
        max_trades_per_day=req.max_trades_per_day,
        keep_native_currency_on_sell=req.keep_native_currency_on_sell,
        prompt_version_id=pv.id,
        rss_feeds=req.rss_feeds,
    )
    db.add(season)
    await db.flush()
    db.add(
        VirtualCashBalance(
            season_id=season.id,
            currency="CZK",
            amount=req.initial_budget_czk,
            reserved_amount=Decimal("0"),
        )
    )
    await db.commit()
    await db.refresh(season)
    return await build_season_hud(db, season)


@router.post("/seasons/{season_id}/autopilot")
async def toggle_autopilot(
    season_id: str,
    enabled: bool = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    season.autopilot_enabled = enabled
    await db.commit()
    return {"season_id": season.id, "autopilot_enabled": season.autopilot_enabled}


@router.post("/seasons/{season_id}/emergency-pause")
async def emergency_pause(
    season_id: str,
    paused: bool = Query(default=True),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    season.status = SeasonStatus.PAUSED.value if paused else SeasonStatus.ACTIVE.value
    if paused:
        mon_res = await db.execute(
            select(Monitor).where(Monitor.season_id == season.id, Monitor.is_active.is_(True))
        )
        for m in mon_res.scalars().all():
            m.is_active = False
    await db.commit()
    return {"season_id": season.id, "status": season.status}


@router.post("/seasons/{season_id}/dry-run")
async def trigger_dry_run(
    season_id: str,
    is_bootstrap: bool = Query(default=False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    return await run_agent_cycle(
        db=db,
        season=season,
        is_bootstrap=is_bootstrap,
        dry_run=True,
        trigger_reason="manual_dry_run",
    )


@router.get("/seasons/{season_id}/whitelist")
async def list_whitelist(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
    )
    return [
        {
            "id": w.id,
            "t212_ticker": w.t212_ticker,
            "yf_ticker": w.yf_ticker,
            "display_name": w.display_name,
            "currency": w.currency,
            "sector": w.sector,
            "unlocked_user_shares": str(w.unlocked_user_shares),
            "is_ticker_halted": w.is_ticker_halted,
            "halt_reason": w.halt_reason,
        }
        for w in res.scalars().all()
    ]


@router.post("/seasons/{season_id}/whitelist")
async def add_whitelist_instrument(
    season_id: str,
    req: WhitelistAddRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    existing = (
        await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == req.t212_ticker,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Ticker '{req.t212_ticker}' is already on the whitelist for this season",
        )
    inst = WhitelistInstrument(
        season_id=season.id,
        t212_ticker=req.t212_ticker,
        yf_ticker=req.yf_ticker,
        display_name=req.display_name or req.yf_ticker,
        currency=req.currency.upper(),
        sector=req.sector,
        quantity_precision=req.quantity_precision,
        unlocked_user_shares=req.unlocked_user_shares,
    )
    db.add(inst)
    await db.commit()
    return {"id": inst.id, "t212_ticker": inst.t212_ticker, "yf_ticker": inst.yf_ticker}


@router.delete("/seasons/{season_id}/whitelist/{instrument_id}")
async def delete_whitelist_instrument(
    season_id: str,
    instrument_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(WhitelistInstrument).where(
            WhitelistInstrument.id == instrument_id,
            WhitelistInstrument.season_id == season.id,
        )
    )
    inst = res.scalar_one_or_none()
    if inst is None:
        raise HTTPException(status_code=404, detail="Whitelist instrument not found")
    await db.delete(inst)
    await db.commit()
    return {"status": "deleted", "id": instrument_id}


@router.post("/seasons/{season_id}/whitelist/{instrument_id}/unhalt")
async def unhalt_whitelist_instrument(
    season_id: str,
    instrument_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(WhitelistInstrument).where(
            WhitelistInstrument.id == instrument_id,
            WhitelistInstrument.season_id == season.id,
        )
    )
    inst = res.scalar_one_or_none()
    if inst is None:
        raise HTTPException(status_code=404, detail="Whitelist instrument not found")
    inst.is_ticker_halted = False
    inst.halt_reason = None
    await db.commit()
    return {"status": "unhalted", "id": instrument_id, "t212_ticker": inst.t212_ticker}


@router.get("/t212/catalog")
async def get_t212_catalog(
    q: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await search_t212_catalog(db, q, limit=limit)


@router.post("/t212/catalog/sync")
async def trigger_t212_catalog_sync(
    force: bool = Query(default=True),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        client = await T212Guard()._get_t212_client(db, user.id)
        inst_count = await sync_t212_catalog(db, client=client, force=force)
        ex_count = await sync_t212_exchanges(db, client=client)
        return {"status": "synced", "instruments": inst_count, "exchanges": ex_count}
    except ValueError:
        inst_count = await sync_t212_catalog(db, client=None, force=force)
        return {"status": "seeded_starter_catalog", "instruments": inst_count, "exchanges": 0}


@router.post("/seasons/{season_id}/reconcile")
async def manual_reconcile_season(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    orders_summary = await reconcile_pending_orders(db, season)
    halted_tickers = await check_live_position_discrepancies(db, season)
    return {"orders": orders_summary, "halted_tickers": halted_tickers}


@router.post("/market/test-ticker")
async def test_yfinance_ticker(
    yf_ticker: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    updated = await fetch_and_cache_batch(db, [yf_ticker], refresh_daily=True)
    row = updated.get(yf_ticker)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Ticker {yf_ticker} could not be fetched from yfinance")
    return {
        "yf_ticker": row.yf_ticker,
        "price": str(row.price),
        "currency": row.currency,
        "rsi_14": str(row.rsi_14) if row.rsi_14 is not None else None,
        "atr_14": str(row.atr_14) if row.atr_14 is not None else None,
    }


@router.get("/seasons/{season_id}/monitors")
async def get_monitors_and_budgets(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    mon_res = await db.execute(
        select(Monitor).where(Monitor.season_id == season.id, Monitor.is_active.is_(True))
    )
    wu_res = await db.execute(
        select(ScheduledWakeup)
        .where(ScheduledWakeup.season_id == season.id, ScheduledWakeup.status.in_(["pending", "deferred"]))
        .order_by(ScheduledWakeup.run_at_utc.asc())
    )
    budgets = await AdmissionController().get_budget_overview(db, user.id)
    return {
        "budgets": budgets,
        "monitors": [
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
            for m in mon_res.scalars().all()
        ],
        "wakeups": [
            {
                "id": w.id,
                "run_at_utc": w.run_at_utc.isoformat(),
                "priority": w.priority,
                "status": w.status,
                "context_note": w.context_note,
            }
            for w in wu_res.scalars().all()
        ],
    }


@router.get("/seasons/{season_id}/journal")
async def get_journal_and_audit(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    j_res = await db.execute(
        select(SurvivalJournal)
        .where(SurvivalJournal.season_id == season.id)
        .order_by(desc(SurvivalJournal.created_at))
        .limit(50)
    )
    a_res = await db.execute(
        select(OrderAuditLog)
        .where(OrderAuditLog.season_id == season.id)
        .order_by(desc(OrderAuditLog.created_at))
        .limit(100)
    )
    return {
        "journal": [
            {
                "id": j.id,
                "entry_type": j.entry_type,
                "summary": j.summary,
                "created_at": j.created_at.isoformat(),
            }
            for j in j_res.scalars().all()
        ],
        "audit_log": [
            {
                "id": a.id,
                "action": a.action,
                "t212_ticker": a.t212_ticker,
                "quantity": str(a.quantity) if a.quantity is not None else None,
                "fill_price": str(a.fill_price) if a.fill_price is not None else None,
                "currency": a.currency,
                "fx_fee_czk": str(a.fx_fee_czk) if a.fx_fee_czk is not None else None,
                "status_code": a.status_code,
                "detail": a.detail,
                "created_at": a.created_at.isoformat(),
            }
            for a in a_res.scalars().all()
        ],
    }


@router.get("/seasons/{season_id}/evaluations")
async def get_evaluations(
    season_id: str,
    provider: str | None = None,
    model_used: str | None = None,
    prompt_version: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    q = (
        select(TradeThesis, ThesisEvaluation)
        .outerjoin(ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id)
        .where(TradeThesis.season_id == season.id)
        .order_by(desc(TradeThesis.created_at))
    )
    if provider:
        q = q.where(TradeThesis.provider == provider)
    if model_used:
        q = q.where(TradeThesis.model_used == model_used)
    if prompt_version:
        q = q.where(TradeThesis.prompt_version_tag == prompt_version)

    rows = list((await db.execute(q)).all())
    return {
        "items": [
            {
                "thesis_id": th.id,
                "yf_ticker": th.yf_ticker,
                "action": th.action,
                "executed": th.executed,
                "provider": th.provider,
                "model_used": th.model_used,
                "prompt_version": th.prompt_version_tag,
                "confidence": str(th.confidence),
                "grounding_status": th.grounding_status,
                "outcome": ev.triple_barrier_outcome if ev else "OPEN",
                "realized_return_pct": str(ev.realized_return_pct) if ev else None,
                "alpha_vs_benchmark_pct": str(ev.alpha_vs_benchmark_pct) if ev else None,
                "brier_score": str(ev.brier_score) if ev and ev.brier_score is not None else None,
                "mae_pct": str(ev.mae_pct) if ev else None,
                "created_at": th.created_at.isoformat(),
            }
            for th, ev in rows
        ]
    }


@router.post("/seasons/{season_id}/post-mortem")
async def trigger_post_mortem(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    lessons = await generate_post_mortem_lessons(db, season)
    season.post_mortem_lessons = lessons
    await db.commit()
    return {"season_id": season.id, "lessons": lessons}


@router.post("/seasons/{season_id}/replay")
async def trigger_historical_replay(
    season_id: str,
    req: ReplayRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    return await run_historical_replay(
        db=db,
        season=season,
        yf_ticker=req.yf_ticker,
        lookback_days=req.lookback_days,
        max_llm_calls=req.max_llm_calls,
        prompt_version_tag=req.prompt_version_tag,
    )


@router.get("/seasons/{season_id}/export")
async def export_season(
    season_id: str,
    format: str = Query(default="md", pattern="^(csv|md)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    if format == "csv":
        content = await export_season_report_csv(db, season)
        return PlainTextResponse(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="season_{season.season_number}_orders.csv"'},
        )
    content = await export_season_report_markdown(db, season)
    return PlainTextResponse(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="season_{season.season_number}_report.md"'},
    )


@router.post("/settings/credentials")
async def upsert_credential(
    req: CredentialUpsertRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    allowed = {"t212_demo", "t212_live", "openrouter", "discord", "telegram"}
    if req.provider not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported provider. Must be one of {sorted(allowed)}")

    enc = encrypt_secret_dict(req.payload)
    res = await db.execute(
        select(EncryptedCredential).where(
            EncryptedCredential.user_id == user.id,
            EncryptedCredential.provider == req.provider,
        )
    )
    cred = res.scalar_one_or_none()
    if cred is None:
        cred = EncryptedCredential(user_id=user.id, provider=req.provider, encrypted_payload=enc)
        db.add(cred)
    else:
        cred.encrypted_payload = enc
    await db.commit()
    return {"status": "saved", "provider": req.provider}


@router.get("/settings/credentials/status")
async def get_credentials_status(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return masked configuration status for each provider — NEVER returns raw secrets."""
    res = await db.execute(
        select(EncryptedCredential.provider, EncryptedCredential.updated_at).where(
            EncryptedCredential.user_id == user.id
        )
    )
    configured = {row[0]: row[1].isoformat() for row in res.all()}
    providers = ["t212_demo", "t212_live", "openrouter", "discord", "telegram"]
    return {
        p: {"configured": p in configured, "updated_at": configured.get(p)}
        for p in providers
    }


@router.get("/prompts")
async def list_prompt_versions(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await ensure_default_prompt_version(db)
    res = await db.execute(select(PromptVersion).order_by(desc(PromptVersion.created_at)))
    return [
        {
            "id": pv.id,
            "version_tag": pv.version_tag,
            "system_prompt": pv.system_prompt,
            "bootstrap_prompt": pv.bootstrap_prompt,
            "devil_advocate_prompt": pv.devil_advocate_prompt,
            "is_active": pv.is_active,
            "created_at": pv.created_at.isoformat(),
        }
        for pv in res.scalars().all()
    ]


@router.post("/prompts")
async def create_prompt_version(
    req: PromptVersionCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    existing = (
        await db.execute(select(PromptVersion).where(PromptVersion.version_tag == req.version_tag))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"Prompt version '{req.version_tag}' already exists")
    pv = PromptVersion(
        version_tag=req.version_tag,
        system_prompt=req.system_prompt,
        bootstrap_prompt=req.bootstrap_prompt,
        devil_advocate_prompt=req.devil_advocate_prompt,
        is_active=True,
    )
    db.add(pv)
    await db.commit()
    return {"id": pv.id, "version_tag": pv.version_tag}


@router.get("/settings/quotas")
async def get_quotas(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(QuotaPolicy).where(QuotaPolicy.user_id == user.id))
    policy = res.scalar_one_or_none()
    if policy is None:
        policy = QuotaPolicy(user_id=user.id)
        db.add(policy)
        await db.commit()
        await db.refresh(policy)

    agy_usage = await get_agy_usage(user.id)
    return {
        "policy": {
            "floor_5h_pct": str(policy.floor_5h_pct),
            "floor_weekly_pct": str(policy.floor_weekly_pct),
            "bot_cap_5h_pct": str(policy.bot_cap_5h_pct),
            "bot_cap_weekly_pct": str(policy.bot_cap_weekly_pct),
            "openrouter_daily_limit": policy.openrouter_daily_limit,
            "openrouter_urgent_reserve": policy.openrouter_urgent_reserve,
            "critical_fallback_mode": policy.critical_fallback_mode,
        },
        "agy_live": {
            "available": agy_usage.available,
            "remaining_5h_pct": str(agy_usage.remaining_5h_pct),
            "remaining_weekly_pct": str(agy_usage.remaining_weekly_pct),
            "reason": agy_usage.reason,
        },
    }


@router.put("/settings/quotas")
async def update_quotas(
    req: QuotaPolicyUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(QuotaPolicy).where(QuotaPolicy.user_id == user.id))
    policy = res.scalar_one_or_none()
    if policy is None:
        policy = QuotaPolicy(user_id=user.id)
        db.add(policy)
    for k, v in req.model_dump().items():
        setattr(policy, k, v)
    await db.commit()
    return {"status": "updated"}


@router.post("/agy/login/start")
async def agy_login_start(user: User = Depends(get_current_user)):
    return await agy_login_manager.start_login(user.id)


@router.post("/agy/login/code")
async def agy_login_submit_code(
    req: AgyCodeSubmitRequest,
    user: User = Depends(get_current_user),
):
    return await agy_login_manager.submit_code(user.id, req.code)


@router.get("/notifications")
async def list_notifications(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(desc(Notification.created_at))
        .limit(30)
    )
    return [
        {
            "id": n.id,
            "level": n.level,
            "title": n.title,
            "message": n.message,
            "is_read": n.is_read,
            "created_at": n.created_at.isoformat(),
        }
        for n in res.scalars().all()
    ]
