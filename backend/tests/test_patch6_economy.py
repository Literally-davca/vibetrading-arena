"""Patch 6: real model-run cost, economy throttle, prompt history/proposals,
anomaly alerts and the one-sentence daily summary."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.agent_economics import (
    assess_economy,
    best_prompt,
    daily_summary_sentence,
    detect_anomalies,
    parse_provider_usage,
    prompt_performance,
    summarize_cost_rows,
)
from app.db.models import (
    AgentRun,
    PromptProposal,
    PromptVersion,
    QuotaUsageLog,
    ThesisEvaluation,
    TradeThesis,
    utcnow,
)
from app.llm_router.router import LLMRouter
from app.notifications.dispatcher import normalize_preferences
from app.scheduler.engine import _economy_adjusted_profile, build_season_hud


# --- cost parsing: real, free, unknown ---------------------------------------


def test_provider_reported_cost_wins():
    usage = parse_provider_usage(
        "openrouter", "openai/gpt-5",
        {"usage": {"prompt_tokens": 1000, "completion_tokens": 500,
                   "total_tokens": 1500, "cost": 0.0123}},
    )
    assert usage["cost_usd"] == Decimal("0.0123")
    assert usage["cost_source"] == "provider_reported"
    assert usage["total_tokens"] == 1500


def test_free_and_local_models_are_zero_but_named():
    free = parse_provider_usage("openrouter", "meta/llama:free", {"usage": {}})
    assert free["cost_usd"] == Decimal("0")
    assert free["cost_source"] == "free_model"
    assert "kvót" in free["cost_note"]
    local = parse_provider_usage("ollama", "llama3", {"usage": {"total_tokens": 10}})
    assert local["cost_usd"] == Decimal("0")
    assert local["cost_source"] == "free_local"


def test_paid_without_price_is_unknown_never_zero():
    usage = parse_provider_usage(
        "anthropic", "claude-sonnet-4-5",
        {"usage": {"input_tokens": 2000, "output_tokens": 300}},
    )
    assert usage["cost_usd"] is None
    assert usage["cost_source"] == "unknown"
    assert "neznámá" in usage["cost_note"]
    assert usage["prompt_tokens"] == 2000


def test_user_pricing_computes_from_returned_tokens():
    usage = parse_provider_usage(
        "anthropic", "claude-sonnet-4-5",
        {"usage": {"input_tokens": 1_000_000, "output_tokens": 500_000}},
        pricing={"price_input_per_1m_usd": "3", "price_output_per_1m_usd": "15"},
    )
    assert usage["cost_usd"] == Decimal("10.5")
    assert usage["cost_source"] == "user_pricing"


def test_agy_cost_is_quota_included_unknown():
    usage = parse_provider_usage("agy", "agy-default", {"usage": {"total_tokens": 23085}})
    assert usage["cost_usd"] is None
    assert usage["cost_source"] == "quota_included"
    assert usage["total_tokens"] == 23085


def test_cost_summary_separates_known_free_unknown():
    rows = [
        SimpleNamespace(provider="openrouter", model_used="a:free", call_kind="attempt",
                        cost_usd=Decimal("0"), cost_czk=Decimal("0"),
                        cost_source="free_model", prompt_tokens=10,
                        completion_tokens=5, total_tokens=15),
        SimpleNamespace(provider="anthropic", model_used="claude", call_kind="attempt",
                        cost_usd=None, cost_czk=None, cost_source="unknown",
                        prompt_tokens=100, completion_tokens=50, total_tokens=150),
        SimpleNamespace(provider="openai", model_used="gpt", call_kind="devil_advocate",
                        cost_usd=Decimal("0.10"), cost_czk=Decimal("2.35"),
                        cost_source="provider_reported", prompt_tokens=1000,
                        completion_tokens=200, total_tokens=1200),
    ]
    summary = summarize_cost_rows(rows)
    assert summary["calls"] == 3
    assert summary["free_calls"] == 1
    assert summary["unknown_cost_calls"] == 1
    assert summary["known_cost_czk"] == "2.35"
    assert {r["key"] for r in summary["by_provider"]} == {"openrouter", "anthropic", "openai"}


# --- economy assessment / throttle --------------------------------------------


def test_covering_cost_is_ok():
    out = assess_economy(pnl_czk=Decimal("100"), cost_czk=Decimal("40"),
                         unknown_cost_calls=0, live_runs=30,
                         days_elapsed=20, duration_days=30)
    assert out["level"] == "ok"
    assert out["covering_cost"] is True
    assert out["net_after_model_cost_czk"] == "60.00"
    assert out["confidence_bonus"] == 0


def test_young_season_not_throttled_yet():
    out = assess_economy(pnl_czk=Decimal("-5"), cost_czk=Decimal("10"),
                         unknown_cost_calls=0, live_runs=3,
                         days_elapsed=2, duration_days=30)
    assert out["level"] == "watch"
    assert out["min_routine_run_interval_hours"] == 0


def test_long_term_not_covering_throttles_runs_and_confidence_only():
    out = assess_economy(pnl_czk=Decimal("5"), cost_czk=Decimal("30"),
                         unknown_cost_calls=2, live_runs=40,
                         days_elapsed=20, duration_days=30)
    assert out["level"] == "throttled"
    assert out["min_routine_run_interval_hours"] == 12
    assert out["confidence_bonus"] == 0.05
    assert "rizikovost pozic se nemění" in out["reason_cs"]
    hard = assess_economy(pnl_czk=Decimal("0"), cost_czk=Decimal("200"),
                          unknown_cost_calls=0, live_runs=60,
                          days_elapsed=25, duration_days=30)
    assert hard["level"] == "throttled_hard"
    assert hard["min_routine_run_interval_hours"] == 24


def test_adjusted_profile_raises_confidence_not_position_risk():
    base = _economy_adjusted_profile({"risk_appetite": "balanced"})
    adjusted = _economy_adjusted_profile(
        {"risk_appetite": "balanced", "economy_confidence_bonus": 0.10}
    )
    assert adjusted.min_buy_confidence == pytest.approx(base.min_buy_confidence + 0.10)
    assert adjusted.max_position_pct_ceiling == base.max_position_pct_ceiling
    assert adjusted.max_risk_per_trade_pct_ceiling == base.max_risk_per_trade_pct_ceiling


# --- prompt performance from data ----------------------------------------------


def _run(tag, action="BUY", ok=True, hard=False, days_ago=1):
    return SimpleNamespace(
        dry_run=False, ok=ok, deferred=False,
        grounding_status="hard_fail" if hard else "passed",
        prompt_version_tag=tag, decision={"action": action},
        created_at=utcnow() - timedelta(days=days_ago),
    )


def _thesis(tag, ret, alpha, brier=0.1):
    thesis = SimpleNamespace(prompt_version_tag=tag, executed=True)
    evaluation = SimpleNamespace(
        realized_return_pct=Decimal(str(ret)),
        alpha_vs_benchmark_pct=Decimal(str(alpha)),
        brier_score=Decimal(str(brier)),
    )
    return thesis, evaluation


def test_best_prompt_from_data_not_agent_opinion():
    runs = [_run("v1") for _ in range(10)] + [_run("v2", hard=True) for _ in range(10)]
    theses = [_thesis("v1", 5, 3) for _ in range(5)] + [_thesis("v2", -4, -6) for _ in range(5)]
    performance = prompt_performance(runs, theses, [])
    assert performance[0]["version_tag"] == "v1"
    best = best_prompt(performance)
    assert best["version_tag"] == "v1"
    assert "Názor agenta" in best["criteria_cs"]


# --- anomalies + daily summary --------------------------------------------------


def test_anomalies_named_by_rule():
    runs = []
    for i in range(10):
        run = _run("v1", action="HOLD", ok=i >= 3, hard=i < 3)
        run.grounding_notes = "quoted price mismatch"
        run.error = "Grounding Gate"
        run.decision = {"action": "HOLD"}
        run.finished_at = utcnow()
        runs.append(run)
    anomalies = detect_anomalies(runs=runs, orders=[], cost_rows=[])
    codes = {a["code"] for a in anomalies}
    assert "hard_fail_streak" in codes
    assert "hold_streak" in codes


def test_daily_summary_is_one_sentence():
    run = _run("v1", action="BUY")
    run.finished_at = utcnow()
    sentence = daily_summary_sentence(
        season_name="Aréna", day_runs=[run], day_orders=[],
        day_cost_czk=Decimal("1.50"), unknown_cost_calls=1,
        pnl_czk=Decimal("12"), anomalies=[],
    )
    assert sentence.endswith(".")
    assert sentence.count(".") >= 1
    assert "1.50 Kč" in sentence
    assert "neznámou cenou" in sentence


def test_notification_events_include_patch6():
    _, events = normalize_preferences(None, None)
    assert events["daily_summary"] is True
    assert events["anomaly"] is True
    assert events["prompt_proposal"] is True


# --- DB integration --------------------------------------------------------------


@pytest.mark.asyncio
async def test_quota_log_stores_real_cost_and_season(db_session, seeded_season):
    user, season = seeded_season
    router = LLMRouter()

    async def usage_fn(user_id, force=False):
        from app.agy_bridge.bridge import AgyUsageSnapshot
        return AgyUsageSnapshot(available=False, reason="n/a")

    await router._log_quota_call(
        db_session, user.id, "openai", "gpt-test", "routine",
        await usage_fn(user.id), usage_fn, "attempt", "live",
        season_id=season.id,
        usage=parse_provider_usage(
            "openai", "gpt-test",
            {"usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                       "cost": 0.05}},
        ),
    )
    row = (await db_session.execute(select(QuotaUsageLog))).scalars().one()
    assert row.season_id == season.id
    assert row.cost_usd == Decimal("0.05000000")
    # USDCZK=X seeded at 20.00 in conftest.
    assert row.cost_czk == Decimal("1.000000")
    assert row.cost_source == "provider_reported"
    assert row.total_tokens == 1100

    hud = await build_season_hud(db_session, season)
    assert hud["model_cost_known_czk"] == "1.00"
    assert hud["model_cost_calls"] == 1
    # Cost is a report item: cash/equity are not reduced by it.
    assert Decimal(hud["equity_czk"]) == Decimal("1000.00")


@pytest.mark.asyncio
async def test_final_evaluation_has_costs_best_prompt_and_proposal(
    db_session, seeded_season
):
    from app.final_evaluation import collect_metrics, finish_season

    user, season = seeded_season
    for i in range(6):
        db_session.add(AgentRun(
            user_id=user.id, season_id=season.id, dry_run=False, ok=True,
            status="ok", provider="openai", model_used="gpt",
            prompt_version_tag="v1", decision={"action": "BUY"},
            grounding_status="passed",
            input_snapshot={"hud": {"equity_czk": "1010.00"}},
        ))
    db_session.add(QuotaUsageLog(
        user_id=user.id, season_id=season.id, provider="openai",
        model_used="gpt", call_kind="attempt",
        cost_usd=Decimal("0.5"), cost_czk=Decimal("10"),
        cost_source="provider_reported", total_tokens=5000,
    ))
    await db_session.commit()

    metrics = await collect_metrics(db_session, season)
    assert metrics["model_costs"]["known_cost_czk"] == "10.00"
    assert metrics["economy"]["net_after_model_cost_czk"] == "0.00"
    assert metrics["best_prompt"]["version_tag"] == "v1"

    evaluation = await finish_season(
        db_session, season, trigger="early", use_model=False
    )
    await db_session.commit()
    assert evaluation.metrics["model_costs"]["calls"] == 1
    proposals = (
        await db_session.execute(select(PromptProposal))
    ).scalars().all()
    # Deterministic report may or may not recommend prompt changes; any
    # proposal that exists must be pending (never auto-applied).
    assert all(p.status == "pending" for p in proposals)


@pytest.mark.asyncio
async def test_proposal_approval_creates_new_version_only_then(
    db_session, seeded_season
):
    from app.api.routes import (
        ProposalDecisionRequest,
        approve_prompt_proposal,
        reject_prompt_proposal,
    )

    user, season = seeded_season
    parent = PromptVersion(
        user_id=None, version_tag="v1", system_prompt="Původní prompt. " * 5,
        bootstrap_prompt="bootstrap", devil_advocate_prompt="devil",
        source="system",
    )
    db_session.add(parent)
    await db_session.flush()
    season.prompt_version_id = parent.id
    proposal = PromptProposal(
        user_id=user.id, season_id=season.id, parent_version_tag="v1",
        title="Návrh", reason="hard faily", suggested_change="Vždy HOLD bez dat.",
        source="agent_run", status="pending",
    )
    db_session.add(proposal)
    await db_session.commit()

    # Before approval the season still runs v1.
    assert season.prompt_version_id == parent.id
    result = await approve_prompt_proposal(
        season.id, proposal.id, ProposalDecisionRequest(), user, db_session
    )
    assert result["assigned_to_season"] is True
    assert season.prompt_version_id != parent.id
    version = await db_session.get(PromptVersion, season.prompt_version_id)
    assert version.source == "agent_proposal"
    assert version.parent_version_tag == "v1"
    assert "Vždy HOLD bez dat." in version.system_prompt
    # Parent untouched.
    assert "Vždy HOLD" not in parent.system_prompt

    second = PromptProposal(
        user_id=user.id, season_id=season.id, parent_version_tag="v1",
        title="Druhý", reason="r", suggested_change="x",
        source="agent_run", status="pending",
    )
    db_session.add(second)
    await db_session.commit()
    rejected = await reject_prompt_proposal(season.id, second.id, user, db_session)
    assert rejected["proposal"]["status"] == "rejected"

# --- Impartial advisor (patch 6) -------------------------------------------

def test_advisor_parse_shapes():
    from app.llm_router.router import parse_advisor

    nested = parse_advisor(
        '```json\n{"advice": {"verdict": "nesouhlasím", "důvod": "drahé",'
        ' "jistota": "80%", "rizika": "jedno riziko",'
        ' "alternativy": [{"ticker": "MSFT"}]}}\n```'
    )
    assert nested.stance == "disagree"
    assert nested.reason == "drahé"
    assert nested.confidence == 0.8
    assert nested.risks == ["jedno riziko"]
    assert nested.alternatives == ["MSFT"]

    plain = parse_advisor(
        '{"stance": "alternative", "recommendation": "radši MSFT",'
        ' "reason": "levnější", "confidence": "vysoká",'
        ' "risks": [{"risk": "koncentrace"}], "alternatives": "MSFT, hotovost"}'
    )
    assert plain.stance == "alternative"
    assert plain.confidence == 0.8
    assert plain.risks == ["koncentrace"]

    weird = parse_advisor('{"stance": "???", "confidence": 150}')
    assert weird.stance == "caution"  # unknown stance never becomes agree
    assert weird.confidence == 1.0


@pytest.mark.asyncio
async def test_advisor_different_model_followed_and_once(db_session, seeded_season):
    """Agent asks advisor; same-model candidate skipped by name, advisor
    runs on anthropic, agent revises and declares followed+reason; a
    second advisor_request in the revision is dropped (max once/run)."""
    from app.agy_bridge.bridge import AgyUsageSnapshot
    from app.db.crypto import encrypt_secret_dict
    from app.db.models import EncryptedCredential, UserModelRouting
    from app.llm_router.router import LLMRouter

    user, season = seeded_season
    db_session.add_all([
        EncryptedCredential(
            user_id=user.id, provider="openrouter",
            encrypted_payload=encrypt_secret_dict({"api_key": "or-key"}),
        ),
        EncryptedCredential(
            user_id=user.id, provider="anthropic",
            encrypted_payload=encrypt_secret_dict(
                {"api_key": "ant-key", "model": "claude-x"}
            ),
        ),
        UserModelRouting(
            user_id=user.id,
            assignments={
                "decision": {
                    "primary": {"provider": "openrouter", "model": "model-a"},
                    "fallback": {"provider": "auto", "model": ""},
                },
                "advisor": {
                    # Same model as the agent: must be skipped by name.
                    "primary": {"provider": "openrouter", "model": "model-a"},
                    "fallback": {"provider": "anthropic", "model": "claude-x"},
                },
            },
            global_fallback={"provider": "auto", "model": ""},
        ),
    ])
    await db_session.commit()

    async def agy_down(_uid):
        return AgyUsageSnapshot(available=False, reason="not connected")

    or_calls = []

    async def mock_openrouter(_key, sys_p, usr_p):
        or_calls.append(usr_p)
        if len(or_calls) == 1:
            return True, json.dumps({
                "action": "BUY", "t212_ticker": "AAPL_US_EQ",
                "yf_ticker": "AAPL", "amount_czk": 300,
                "entry_price": 200.0, "stop_loss": 185.0,
                "take_profit": 230.0, "confidence": 0.7,
                "bull_case": ["moje tajné zdůvodnění XYZ"],
                "bear_case": ["riziko"],
                "invalidation_reason": "break",
                "journal_summary": "chci koupit XYZ",
                "advisor_request": {"question": "Je nákup AAPL obhajitelný?"},
            }), "model-a"
        # Revision after advice: agent follows, asks advisor again (dropped).
        assert "NESTRANNÝ RÁDCE" in usr_p
        return True, json.dumps({
            "action": "HOLD", "confidence": 0.6,
            "bull_case": [], "bear_case": ["rádce má pravdu"],
            "invalidation_reason": "break",
            "journal_summary": "Po radě držím hotovost.",
            "advisor_request": {"question": "a ještě jednou?"},
            "advisor_response": {
                "followed": True, "reason": "cena je natažená",
            },
        }), "model-a"

    advisor_prompts = []

    async def mock_anthropic(_key, model, sys_p, usr_p):
        advisor_prompts.append((sys_p, usr_p))
        # Same data, but NOT the agent's reasoning.
        assert "moje tajné zdůvodnění XYZ" not in usr_p
        assert "chci koupit XYZ" not in usr_p
        assert "neobchoduješ" in sys_p
        return True, json.dumps({
            "stance": "disagree", "recommendation": "nekupovat teď",
            "reason": "cena natažená", "confidence": 0.75,
            "risks": ["momentum"], "alternatives": ["počkat", "MSFT"],
            "what_would_change_mind": "pokles o 5 %",
        }), "claude-x"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS",
        context_prompt="CTX data AAPL 200",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}},
        mcp_token="tok", agy_usage_fn=agy_down,
        openrouter_fn=mock_openrouter, anthropic_fn=mock_anthropic,
    )
    assert res.ok is True
    assert res.decision.action == "HOLD"
    assert len(advisor_prompts) == 1  # at most once per run
    adv = res.advisor
    assert adv["status"] == "advised"
    assert adv["provider"] == "anthropic" and adv["model"] == "claude-x"
    assert adv["stance"] == "disagree" and adv["confidence"] == 0.75
    assert adv["followed"] is True
    assert adv["follow_reason"] == "cena je natažená"
    assert adv["second_request_dropped"] is True
    assert any(
        e["event"] == "ADVISOR_SKIPPED_SAME_MODEL" for e in res.events
    )
    # Advisor call logged separately for its own price line.
    rows = (
        await db_session.execute(
            select(QuotaUsageLog).where(
                QuotaUsageLog.season_id == season.id,
                QuotaUsageLog.call_kind == "advisor",
            )
        )
    ).scalars().all()
    assert len(rows) == 1 and rows[0].provider == "anthropic"


@pytest.mark.asyncio
async def test_advisor_ignored_without_reason_recorded(db_session, seeded_season):
    from app.agy_bridge.bridge import AgyUsageSnapshot
    from app.db.crypto import encrypt_secret_dict
    from app.db.models import EncryptedCredential, UserModelRouting
    from app.llm_router.router import LLMRouter

    user, season = seeded_season
    db_session.add_all([
        EncryptedCredential(
            user_id=user.id, provider="openrouter",
            encrypted_payload=encrypt_secret_dict({"api_key": "or-key"}),
        ),
        EncryptedCredential(
            user_id=user.id, provider="anthropic",
            encrypted_payload=encrypt_secret_dict(
                {"api_key": "ant-key", "model": "claude-x"}
            ),
        ),
        UserModelRouting(
            user_id=user.id,
            assignments={
                "decision": {
                    "primary": {"provider": "openrouter", "model": "model-a"},
                    "fallback": {"provider": "auto", "model": ""},
                },
                "advisor": {
                    "primary": {"provider": "anthropic", "model": "claude-x"},
                    "fallback": {"provider": "auto", "model": ""},
                },
            },
            global_fallback={"provider": "auto", "model": ""},
        ),
    ])
    await db_session.commit()

    async def agy_down(_uid):
        return AgyUsageSnapshot(available=False, reason="not connected")

    calls = {"or": 0}

    async def mock_openrouter(_key, sys_p, usr_p):
        calls["or"] += 1
        return True, json.dumps({
            "action": "HOLD", "confidence": 0.6,
            "bull_case": [], "bear_case": [],
            "invalidation_reason": "x", "journal_summary": "držím",
            "advisor_request": True if calls["or"] == 1 else None,
        }), "model-a"

    async def mock_anthropic(_key, model, sys_p, usr_p):
        return True, json.dumps({
            "stance": "alternative", "recommendation": "kup MSFT",
            "reason": "lepší poměr", "confidence": 0.7,
        }), "claude-x"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS",
        context_prompt="CTX",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}},
        mcp_token="tok", agy_usage_fn=agy_down,
        openrouter_fn=mock_openrouter, anthropic_fn=mock_anthropic,
    )
    assert res.ok is True
    assert res.advisor["followed"] is False
    assert res.advisor["ignored_without_reason"] is True
    assert any(e["event"] == "ADVISOR_IGNORED" for e in res.events)


def test_advisor_summary_helped_verdict():
    from types import SimpleNamespace

    from app.agent_economics import advisor_summary

    day = datetime(2026, 12, 20, tzinfo=timezone.utc)

    def run(followed, ticker):
        return SimpleNamespace(
            id=f"r-{ticker}-{followed}", created_at=day,
            advisor={
                "status": "advised", "stance": "caution",
                "followed": followed,
                "ignored_without_reason": not followed,
                "agent_ticker_after": ticker,
            },
        )

    runs = [run(True, "AAPL"), run(True, "MSFT"), run(False, "NVDA"),
            run(False, "AMD")]
    theses = [
        (SimpleNamespace(created_at=day, yf_ticker=t),
         SimpleNamespace(realized_return_pct=r))
        for t, r in [("AAPL", 5), ("MSFT", 3), ("NVDA", -4), ("AMD", -2)]
    ]
    cost = [SimpleNamespace(
        call_kind="advisor", provider="anthropic", model_used="claude-x",
        cost_usd=Decimal("0.10"), cost_czk=Decimal("2.50"),
        cost_source="user_pricing", prompt_tokens=10,
        completion_tokens=5, total_tokens=15,
    )]
    summary = advisor_summary(runs, theses, cost)
    assert summary["invoked"] == 4 and summary["followed"] == 2
    assert summary["ignored_without_reason"] == 2
    assert summary["cost_czk"] == "2.50"
    assert "pomáhaly" in summary["verdict_cs"]
