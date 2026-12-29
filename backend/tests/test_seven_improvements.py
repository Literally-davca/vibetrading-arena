"""Seven improvements: manual run, history, post-mortem, notifications,
benchmark, multi-agent (max 3), hybrid diary. Varied shapes per David's
standing request."""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.agy_bridge.bridge import AgyUsageSnapshot
from app.api import routes
from app.api.routes import (
    BenchmarkRequest,
    CloneAgentRequest,
    NotificationSettingsRequest,
    RunNowRequest,
    agents_comparison,
    clone_agent,
    get_diary,
    get_notification_settings,
    run_check_now,
    update_benchmark,
    update_notification_settings,
)
from app.db.crypto import encrypt_secret_dict
from app.db.models import (
    AgentRun,
    ArenaSeason,
    EncryptedCredential,
    Notification,
    QuotaPolicy,
    SurvivalJournal,
    TradeThesis,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.evaluator.nightly import (
    generate_post_mortem_lessons,
    record_closed_trade_post_mortem,
)
from app.insights import benchmark_series, build_diary, build_history, normalize_range
from app.llm_router.router import LLMRouter, _extract_narrative
from app.notifications.dispatcher import normalize_preferences, notify_event


def _hold_json():
    return json.dumps({
        "action": "HOLD", "confidence": 0.6,
        "bull_case": ["x"], "bear_case": ["y"],
        "invalidation_reason": "z", "journal_summary": "držím",
    })


# 1. Manual run / quota override ---------------------------------------------

@pytest.mark.asyncio
async def test_manual_override_bypasses_internal_floors_not_availability(db_session, seeded_season):
    user, _ = seeded_season
    router = LLMRouter()
    low = AgyUsageSnapshot(available=True, remaining_5h_pct=Decimal("1"),
                           remaining_weekly_pct=Decimal("1"))
    ok, reason = await router.check_agy_allowed(db_session, user.id, low)
    assert not ok and "reserve floor" in reason
    ok, reason = await router.check_agy_allowed(db_session, user.id, low, override=True)
    assert ok and "manual override" in reason
    gone = AgyUsageSnapshot(available=False, reason="not logged in")
    ok, reason = await router.check_agy_allowed(db_session, user.id, gone, override=True)
    assert not ok and "not logged in" in reason  # real provider limit named


@pytest.mark.asyncio
async def test_manual_override_openrouter_limit_and_missing_key(db_session, seeded_season):
    user, _ = seeded_season
    router = LLMRouter()
    ok, reason, _ = await router.check_openrouter_allowed(db_session, user.id, override=True)
    assert not ok and "not configured" in reason
    db_session.add(EncryptedCredential(
        user_id=user.id, provider="openrouter",
        encrypted_payload=encrypt_secret_dict({"api_key": "k"})))
    policy = (await db_session.execute(
        select(QuotaPolicy).where(QuotaPolicy.user_id == user.id))).scalar_one()
    policy.openrouter_daily_limit = 0
    policy.openrouter_urgent_reserve = 0
    await db_session.commit()
    ok, _, _ = await router.check_openrouter_allowed(db_session, user.id)
    assert not ok
    ok, reason, key = await router.check_openrouter_allowed(db_session, user.id, override=True)
    assert ok and "manual override" in reason and key == "k"


@pytest.mark.asyncio
async def test_run_now_endpoint_passes_focus_and_override(db_session, seeded_season, monkeypatch):
    user, season = seeded_season
    captured = {}

    async def fake_cycle(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(routes, "run_agent_cycle", fake_cycle)
    await run_check_now(season.id, RunNowRequest(focus="  AAPL po otevření  "),
                        user=user, db=db_session)
    assert captured["focus"] == "AAPL po otevření"
    assert captured["manual"] is True and captured["quota_override"] is True
    await run_check_now(season.id, None, user=user, db=db_session)
    assert captured["focus"] == ""  # focus optional


@pytest.mark.asyncio
async def test_run_now_completed_season_409(db_session, seeded_season):
    user, season = seeded_season
    season.status = "completed"
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await run_check_now(season.id, RunNowRequest(), user=user, db=db_session)
    assert exc.value.status_code == 409


# 2. History / ranges / markers ------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("all", "all"), ("den", "day"), ("týden", "week"), ("měsíc", "month"),
    ("kvartál", "quarter"), ("nonsense", "all"), (None, "all"), ("", "all"),
])
def test_normalize_range_aliases(raw, expected):
    assert normalize_range(raw) == expected


@pytest.mark.asyncio
async def test_history_points_markers_and_range_anchor(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season
    now = utcnow()
    season.started_at = now - timedelta(days=60)
    db_session.add(SurvivalJournal(
        season_id=season.id, entry_type="run", summary="old",
        hud_snapshot={"equity_czk": "900"}, created_at=now - timedelta(days=30)))
    db_session.add(AgentRun(
        user_id=season.user_id, season_id=season.id, ok=True,
        decision={"action": "BUY", "yf_ticker": "AAPL", "journal_summary": "kupuju"},
        execution={"ok": True}, input_snapshot={"hud": {"equity_czk": "950"}},
        created_at=now - timedelta(hours=2), finished_at=now - timedelta(hours=2)))
    await db_session.commit()
    monkeypatch.setattr("app.insights._download_raw_bars_sync", lambda *a: [])
    hist = await build_history(db_session, season, "week",
                               current_equity_czk=Decimal("990"), now=now)
    values = [p["equity_czk"] for p in hist["points"]]
    assert values[0] == "900"  # anchor from before the window
    assert values[-1] == "990"
    assert hist["markers"][0]["action"] == "BUY"
    assert hist["markers"][0]["reason"] == "kupuju"
    assert hist["benchmark"]["available"] is False
    assert hist["benchmark"]["reason"] in ("no_bars", "no_history_bars")


# 5. Benchmark -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_benchmark_buy_and_hold_normalised(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season
    season.target_benchmark = "VWCE.DE"
    bars = [
        {"date": "2026-12-01", "close": Decimal("100")},
        {"date": "2026-12-10", "close": Decimal("110")},
        {"date": "2026-12-20", "close": Decimal("105")},
    ]
    monkeypatch.setattr("app.insights._download_raw_bars_sync", lambda *a: bars)
    bench = await benchmark_series(db_session, season)
    assert bench["available"] is True
    assert bench["return_pct"] == "5.00"
    assert bench["value_czk"] == "1050.00"
    assert bench["points"][1]["equity_czk"] == "1100.00"


@pytest.mark.asyncio
async def test_benchmark_fetch_failure_named(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season

    def boom(*_a):
        raise RuntimeError("yahoo down")

    monkeypatch.setattr("app.insights._download_raw_bars_sync", boom)
    bench = await benchmark_series(db_session, season)
    assert bench["available"] is False and bench["reason"] == "fetch_failed"


@pytest.mark.asyncio
async def test_benchmark_setting_endpoint(db_session, seeded_season):
    user, season = seeded_season
    out = await update_benchmark(season.id, BenchmarkRequest(yf_ticker=" vwce.de "),
                                 user=user, db=db_session)
    assert out["benchmark_ticker"] == "VWCE.DE"
    assert season.target_benchmark == "VWCE.DE"
    with pytest.raises(Exception):
        BenchmarkRequest(yf_ticker="bad ticker")


# 3. Post-mortem on closed trade ------------------------------------------------

async def _closed_setup(db_session, season, *, confidence="0.8"):
    db_session.add(TradeThesis(
        user_id=season.user_id, season_id=season.id, t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL", action="BUY", executed=True, entry_price=Decimal("200"),
        confidence=Decimal(confidence), bull_case=["services growth"],
        provider="agy", model_used="m", created_at=utcnow() - timedelta(days=3)))
    db_session.add(VirtualPosition(
        season_id=season.id, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
        quantity=Decimal("0"), avg_entry_price=Decimal("200"), currency="USD"))
    await db_session.commit()


@pytest.mark.asyncio
async def test_post_mortem_winning_and_losing_thesis(db_session, seeded_season):
    _user, season = seeded_season
    await _closed_setup(db_session, season)
    lesson = await record_closed_trade_post_mortem(
        db_session, season, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
        sell_price=Decimal("220"), reason="TP")
    assert "teze vyšla" in lesson and "10.00" in lesson
    assert season.post_mortem_lessons[-1] == lesson
    lesson2 = await record_closed_trade_post_mortem(
        db_session, season, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
        sell_price=Decimal("180"), reason="SL")
    assert "teze nevyšla" in lesson2 and "sebedůvěru" not in lesson2
    assert "sniž jistotu" in lesson2  # high-confidence loss calibration


@pytest.mark.asyncio
async def test_post_mortem_without_entry_is_none(db_session, seeded_season):
    _user, season = seeded_season
    assert await record_closed_trade_post_mortem(
        db_session, season, t212_ticker="XXXX", sell_price=Decimal("10")) is None
    assert await record_closed_trade_post_mortem(
        db_session, season, t212_ticker="XXXX", sell_price=None) is None


@pytest.mark.asyncio
async def test_season_post_mortem_keeps_closed_trade_lessons(db_session, seeded_season):
    _user, season = seeded_season
    season.post_mortem_lessons = ["Post-mortem AAPL: teze vyšla."]
    await db_session.commit()
    lessons = await generate_post_mortem_lessons(db_session, season)
    assert "Post-mortem AAPL: teze vyšla." in lessons


# 4. Notifications ---------------------------------------------------------------

@pytest.mark.parametrize("channels,events,exp_ch,exp_ev", [
    (None, None, True, True),
    ({"email": True, "discord": False}, {"trade": False}, True, True),
    (["aplikace", "e-mail"], ["obchod"], True, True),
    ({"unknown": True}, {"unknown": True}, True, True),
])
def test_normalize_preferences_shapes(channels, events, exp_ch, exp_ev):
    ch, ev = normalize_preferences(channels, events)
    assert set(ch) == {"in_app", "discord", "telegram", "email"}
    assert set(ev) == {"trade", "loss_budget", "run_failed", "daily_summary", "anomaly", "prompt_proposal"}


def test_normalize_preferences_list_means_only_these():
    ch, ev = normalize_preferences(["discord"], ["selhani"])
    assert ch == {"in_app": False, "discord": True, "telegram": False, "email": False}
    assert ev == {"trade": False, "loss_budget": False, "run_failed": True,
                  "daily_summary": False, "anomaly": False, "prompt_proposal": False}


@pytest.mark.asyncio
async def test_notify_event_respects_event_and_channel_settings(db_session, seeded_season):
    user, _season = seeded_season
    await update_notification_settings(
        NotificationSettingsRequest(
            channels={"in_app": True, "discord": False, "telegram": False, "email": False},
            events={"trade": True, "loss_budget": True, "run_failed": False}),
        user=user, db=db_session)
    out = await notify_event(db_session, user.id, "run_failed", "t", "m")
    assert out["sent"] is False and out["reason"] == "event_disabled:run_failed"
    out = await notify_event(db_session, user.id, "trade", "BUY AAPL", "m")
    assert out["sent"] is True and out["channels"] == ["in_app"]
    await db_session.commit()
    rows = (await db_session.execute(select(Notification))).scalars().all()
    assert len(rows) == 1 and rows[0].title == "BUY AAPL"


@pytest.mark.asyncio
async def test_notification_settings_email_unavailable_named(db_session, seeded_season):
    user, _season = seeded_season
    out = await get_notification_settings(user=user, db=db_session)
    assert out["channels"]["in_app"] is True
    assert out["events"] == {"trade": True, "loss_budget": True, "run_failed": True,
                             "daily_summary": True, "anomaly": True, "prompt_proposal": True}
    if not out["email_available"]:
        assert "SMTP" in out["email_unavailable_reason"]


# 6. Multi-agent -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_clone_agent_same_budget_whitelist_diff_model_risk(db_session, seeded_season):
    user, season = seeded_season
    hud = await clone_agent(
        season.id,
        CloneAgentRequest(name="Agent B", preferred_provider="openrouter",
                          preferred_model="some/model:free", risk_appetite="aggressive"),
        user=user, db=db_session)
    assert hud["season_name"] == "Agent B"
    assert Decimal(hud["initial_budget_czk"]) == Decimal(season.initial_budget_czk)
    assert hud["preferred_provider"] == "openrouter"
    wl = (await db_session.execute(select(WhitelistInstrument).where(
        WhitelistInstrument.season_id == hud["season_id"]))).scalars().all()
    assert [w.yf_ticker for w in wl] == ["AAPL"]
    assert all(Decimal(w.unlocked_user_shares) == 0 for w in wl)


@pytest.mark.asyncio
async def test_clone_agent_limit_three_and_comparison(db_session, seeded_season):
    user, season = seeded_season
    await clone_agent(season.id, CloneAgentRequest(name="Agent B"), user=user, db=db_session)
    await clone_agent(season.id, CloneAgentRequest(name="Agent C"), user=user, db=db_session)
    with pytest.raises(HTTPException) as exc:
        await clone_agent(season.id, CloneAgentRequest(name="Agent D"), user=user, db=db_session)
    assert exc.value.status_code == 409
    comp = await agents_comparison(user=user, db=db_session)
    assert comp["max_agents"] == 3 and len(comp["agents"]) == 3


@pytest.mark.asyncio
async def test_preferred_provider_tried_first(db_session, seeded_season):
    user, season = seeded_season
    season.preferred_provider = "openrouter"
    db_session.add(EncryptedCredential(
        user_id=user.id, provider="openrouter",
        encrypted_payload=encrypt_secret_dict({"api_key": "k"})))
    await db_session.commit()

    async def usage_ok(_uid):
        return AgyUsageSnapshot(available=True, remaining_5h_pct=Decimal("90"),
                                remaining_weekly_pct=Decimal("90"))

    async def or_fn(_k, _s, _u):
        return True, _hold_json(), "or-model"

    async def agy_fn(**_kw):
        raise AssertionError("agy must not be called when openrouter preferred")

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="S", context_prompt="C",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200"}},
        mcp_token="t", agy_usage_fn=usage_ok, agy_run_fn=agy_fn, openrouter_fn=or_fn)
    assert res.ok and res.provider == "openrouter"


# 7. Hybrid diary ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_diary_deterministic_without_model(db_session, seeded_season):
    _user, season = seeded_season
    db_session.add(AgentRun(
        user_id=season.user_id, season_id=season.id, ok=True,
        decision={"action": "HOLD"}, summary="čekám na data"))
    await db_session.commit()
    diary = await build_diary(db_session, season)
    assert diary["narrative"] is None and diary["hybrid"] is False
    assert "Běhů agenta: 1" in diary["deterministic"]
    assert "čekám na data" in diary["deterministic"]


@pytest.mark.asyncio
async def test_diary_endpoint_and_stored_narrative(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(SurvivalJournal(
        season_id=season.id, entry_type="diary", summary="narativ",
        hud_snapshot={"narrative": "Dnes jsem držel hotovost.",
                      "narrative_provider": "agy", "narrative_model": "m"}))
    await db_session.commit()
    diary = await get_diary(season.id, day=None, user=user, db=db_session)
    assert diary["hybrid"] is True
    assert diary["narrative"] == "Dnes jsem držel hotovost."
    with pytest.raises(HTTPException):
        await get_diary(season.id, day="24.12.2026", user=user, db=db_session)


@pytest.mark.parametrize("raw,expected", [
    ('{"narrative": "Text."}', "Text."),
    ('```json\n{"narrative": "Text."}\n```', "Text."),
    ('{"conversation_id": "x", "structured_output": {"narrative": "Text."}}', "Text."),
    ('{"response": "{\\"narrative\\": \\"Text.\\"}"}', "Text."),
    ("Prostý text bez JSON.", "Prostý text bez JSON."),
    ("", ""),
])
def test_extract_narrative_shapes(raw, expected):
    assert _extract_narrative(raw) == expected
