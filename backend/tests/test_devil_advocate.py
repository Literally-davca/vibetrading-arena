"""Regression: Devil's Advocate must return a review, not a decision.

Production log 2026-12-23: every BUY was defensively rejected with
"approve_trade Field required, input={'action': 'BUY', 'bear_c...,
'yf_ticker': 'AMZN'}" — the model returned an AgentDecision instead of a
Bear review. Root cause: _invoke forced AgentDecisionSchema's
--json-schema on every agy call, including devil_advocate.
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.agy_bridge.bridge import AgyUsageSnapshot
from app.db.crypto import encrypt_secret_dict
from app.db.models import EncryptedCredential, utcnow
from app.llm_router.router import LLMRouter, parse_devil_advocate

DECISION = {
    "action": "BUY",
    "t212_ticker": "AAPL_US_EQ",
    "yf_ticker": "AAPL",
    "amount_czk": 300,
    "entry_price": 200.5,
    "stop_loss": 185.0,
    "take_profit": 230.0,
    "bull_case": ["Strong services"],
    "bear_case": ["High valuation"],
    "invalidation_reason": "Breaks SMA50",
    "journal_summary": "BUY AAPL",
}
REVIEW = {
    "approve_trade": True,
    "critical_flaws": ["FX spread 0.15%"],
    "verdict_summary": "Acceptable R/R.",
}
SNAPSHOTS = {"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}}


def test_parse_review_aliases_and_string_flaws():
    review = parse_devil_advocate(json.dumps({
        "approved": "yes",
        "risks": "FX spread",
        "summary": "OK",
        "action": "BUY",  # stray decision keys are dropped, not fatal
    }))
    assert review.approve_trade is True
    assert review.critical_flaws == ["FX spread"]
    assert review.verdict_summary == "OK"


def test_parse_nested_review_and_agy_envelope():
    nested = parse_devil_advocate(json.dumps({"bear_review": REVIEW}))
    assert nested.approve_trade is True
    envelope = parse_devil_advocate(json.dumps({
        "conversation_id": "abc",
        "status": "SUCCESS",
        "structured_output": REVIEW,
        "usage": {"total_tokens": 123},
    }))
    assert envelope.approve_trade is True


def test_decision_echo_is_not_a_review():
    # Must stay invalid so the caller retries; never infer approval.
    with pytest.raises(ValidationError, match="approve_trade"):
        parse_devil_advocate(json.dumps(DECISION))


@pytest.mark.asyncio
async def test_agy_devil_call_uses_review_schema_not_decision_schema(db_session, seeded_season):
    _user, season = seeded_season
    schemas: list[dict] = []

    async def mock_usage(_uid: str) -> AgyUsageSnapshot:
        return AgyUsageSnapshot(
            available=True,
            remaining_5h_pct=Decimal("90.0"),
            remaining_weekly_pct=Decimal("90.0"),
            window_5h_reset_at=utcnow() + timedelta(hours=3),
            window_weekly_reset_at=utcnow() + timedelta(days=5),
        )

    async def mock_agy(*, user_id, prompt, mcp_token, json_schema=None):
        schemas.append(json_schema or {})
        required = set((json_schema or {}).get("required") or [])
        if "approve_trade" in required:
            assert "approve_trade" in prompt  # contract appended to prompt
            return True, json.dumps(REVIEW), "agy-default"
        return True, json.dumps(DECISION), "agy-default"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=mock_usage, agy_run_fn=mock_agy,
    )
    assert res.ok is True
    assert res.devil_advocate is not None
    assert res.devil_advocate.approve_trade is True
    assert len(schemas) == 2
    assert "action" in schemas[0]["required"]
    assert schemas[1]["required"] == ["approve_trade"]


@pytest.mark.asyncio
async def test_devil_decision_echo_retries_once_then_approves(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(EncryptedCredential(
        user_id=user.id, provider="openrouter",
        encrypted_payload=encrypt_secret_dict({"api_key": "or-free-test-key"}),
    ))
    await db_session.commit()
    calls: list[str] = []

    async def mock_usage(_uid: str) -> AgyUsageSnapshot:
        return AgyUsageSnapshot(available=False, reason="not connected")

    async def mock_openrouter(_key, sys_p, usr_p):
        calls.append(sys_p)
        if len(calls) == 1:
            return True, json.dumps(DECISION), "free-model"
        if len(calls) == 2:
            # Exact production failure: decision echoed instead of review.
            return True, json.dumps(DECISION), "free-model"
        assert "BEAR REVIEW ERROR" in usr_p
        return True, json.dumps(REVIEW), "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=mock_usage, openrouter_fn=mock_openrouter,
    )
    assert res.ok is True
    assert res.devil_advocate is not None
    assert res.devil_advocate.approve_trade is True
    assert len(calls) == 3  # attempt + devil + devil retry
    assert "approve_trade" in calls[1]  # contract in devil system prompt


@pytest.mark.asyncio
async def test_devil_unparseable_twice_still_rejects_defensively(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(EncryptedCredential(
        user_id=user.id, provider="openrouter",
        encrypted_payload=encrypt_secret_dict({"api_key": "or-free-test-key"}),
    ))
    await db_session.commit()
    calls = 0

    async def mock_usage(_uid: str) -> AgyUsageSnapshot:
        return AgyUsageSnapshot(available=False, reason="not connected")

    async def mock_openrouter(_key, sys_p, usr_p):
        nonlocal calls
        calls += 1
        return True, json.dumps(DECISION), "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=mock_usage, openrouter_fn=mock_openrouter,
    )
    assert res.ok is True
    assert res.devil_advocate is not None
    assert res.devil_advocate.approve_trade is False
    assert "after retry" in res.devil_advocate.critical_flaws[0]
    assert calls == 3


# --- Parser variety: shapes free models actually emit in production ---

@pytest.mark.parametrize("raw,expected", [
    # markdown fence / prose around JSON
    ("```json\n" + json.dumps(REVIEW) + "\n```", True),
    ("Tady je review: " + json.dumps(REVIEW) + " Konec.", True),
    # string / int booleans, incl. Czech
    (json.dumps({"approve_trade": "false", "critical_flaws": ["x"]}), False),
    (json.dumps({"approve_trade": "ne", "critical_flaws": ["x"]}), False),
    (json.dumps({"approve_trade": 1}), True),
    (json.dumps({"approve_trade": 0, "critical_flaws": ["x"]}), False),
    # verdict token instead of boolean
    (json.dumps({"verdict": "reject", "risks": ["FX"]}), False),
    (json.dumps({"decision": "approved"}), True),
    # flaws as objects, summary under rationale
    (json.dumps({"approve_trade": False,
                 "critical_flaws": [{"flaw": "Koncentrace"}, {"risk": "FX"}],
                 "rationale": "Ne"}), False),
    # agy envelope with response string
    ('[{"approve_trade": true}]', True),  # list-wrapped object
    (json.dumps({"conversation_id": "x", "status": "SUCCESS",
                 "response": json.dumps(REVIEW), "usage": {}}), True),
])
def test_parse_devil_variety(raw, expected):
    assert parse_devil_advocate(raw).approve_trade is expected


@pytest.mark.parametrize("raw", [
    "",
    "not json at all",
    "{}",
    json.dumps({"approve_trade": None}),
    json.dumps({"approve_trade": "maybe"}),
    json.dumps({"critical_flaws": ["x"], "verdict_summary": "no verdict"}),
    json.dumps(DECISION),  # decision echo: never inferred approval
    json.dumps({**DECISION, "bear_case": ["a", "b"]}),
])
def test_parse_devil_rejects_unusable(raw):
    with pytest.raises(Exception):
        parse_devil_advocate(raw)


def test_parse_devil_preserves_rejection_reasons():
    review = parse_devil_advocate(json.dumps({
        "approve_trade": False,
        "critical_flaws": [{"flaw": "Koncentrace"}, {"risk": "FX"}],
        "rationale": "Ne",
    }))
    assert review.critical_flaws == ["Koncentrace", "FX"]
    assert review.verdict_summary == "Ne"


async def _openrouter_season(db_session, user):
    db_session.add(EncryptedCredential(
        user_id=user.id, provider="openrouter",
        encrypted_payload=encrypt_secret_dict({"api_key": "or-free-test-key"}),
    ))
    await db_session.commit()


async def _no_agy(_uid):
    return AgyUsageSnapshot(available=False, reason="not connected")


@pytest.mark.asyncio
async def test_devil_rejection_is_preserved_not_retried(db_session, seeded_season):
    """A parseable approve=false is a real verdict: no retry, no flip."""
    user, season = seeded_season
    await _openrouter_season(db_session, user)
    calls = 0

    async def mock_openrouter(_key, sys_p, usr_p):
        nonlocal calls
        calls += 1
        if calls == 1:
            return True, json.dumps(DECISION), "free-model"
        return True, json.dumps({
            "approve_trade": False,
            "critical_flaws": ["Přílišná koncentrace"],
            "verdict_summary": "Zamítám.",
        }), "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openrouter_fn=mock_openrouter,
    )
    assert res.devil_advocate.approve_trade is False
    assert res.devil_advocate.critical_flaws == ["Přílišná koncentrace"]
    assert calls == 2


@pytest.mark.asyncio
async def test_devil_malformed_json_retries_with_contract(db_session, seeded_season):
    user, season = seeded_season
    await _openrouter_season(db_session, user)
    outputs = [json.dumps(DECISION), '{"approve_trade": tru', json.dumps(REVIEW)]
    prompts: list[str] = []

    async def mock_openrouter(_key, sys_p, usr_p):
        prompts.append(usr_p)
        return True, outputs[len(prompts) - 1], "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openrouter_fn=mock_openrouter,
    )
    assert res.devil_advocate.approve_trade is True
    assert "BEAR REVIEW ERROR" in prompts[2]
    assert any(e["event"] == "DEVIL_ADVOCATE_PARSE_FAILED" for e in res.events)
    assert len(res.raw_outputs) == 3


@pytest.mark.asyncio
async def test_devil_provider_failure_rejects_without_retry(db_session, seeded_season):
    user, season = seeded_season
    await _openrouter_season(db_session, user)
    calls = 0

    async def mock_openrouter(_key, sys_p, usr_p):
        nonlocal calls
        calls += 1
        if calls == 1:
            return True, json.dumps(DECISION), "free-model"
        return False, "HTTP 429 rate limited", "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openrouter_fn=mock_openrouter,
    )
    assert res.devil_advocate.approve_trade is False
    assert "429" in res.devil_advocate.critical_flaws[0]
    assert calls == 2  # provider failure is not a parse retry


@pytest.mark.asyncio
async def test_devil_retry_quota_logged_per_call(db_session, seeded_season):
    from sqlalchemy import select

    from app.db.models import QuotaUsageLog

    user, season = seeded_season
    await _openrouter_season(db_session, user)
    outputs = [json.dumps(DECISION), json.dumps(DECISION), json.dumps(REVIEW)]
    calls = 0

    async def mock_openrouter(_key, sys_p, usr_p):
        nonlocal calls
        calls += 1
        return True, outputs[calls - 1], "free-model"

    await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openrouter_fn=mock_openrouter,
    )
    logs = (await db_session.execute(select(QuotaUsageLog))).scalars().all()
    assert len(logs) == 3
    assert "[devil_advocate]" in logs[1].model_used
    assert "[devil_advocate_retry]" in logs[2].model_used


@pytest.mark.asyncio
async def test_hold_and_sell_skip_devil_review(db_session, seeded_season):
    user, season = seeded_season
    await _openrouter_season(db_session, user)
    calls = 0

    async def mock_openrouter(_key, sys_p, usr_p):
        nonlocal calls
        calls += 1
        return True, json.dumps({
            "action": "HOLD", "bull_case": ["x"], "bear_case": ["y"],
            "journal_summary": "hold",
        }), "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openrouter_fn=mock_openrouter,
    )
    assert res.devil_advocate is None
    assert calls == 1


@pytest.mark.asyncio
async def test_custom_devil_prompt_still_gets_contract(db_session, seeded_season):
    """Stored custom prompts predate the contract; it must be appended."""
    user, season = seeded_season
    await _openrouter_season(db_session, user)
    systems: list[str] = []

    async def mock_openrouter(_key, sys_p, usr_p):
        systems.append(sys_p)
        if len(systems) == 1:
            return True, json.dumps(DECISION), "free-model"
        return True, json.dumps(REVIEW), "free-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        devil_advocate_prompt="Buď přísný kritik.",
        agy_usage_fn=_no_agy, openrouter_fn=mock_openrouter,
    )
    assert res.devil_advocate.approve_trade is True
    assert systems[1].startswith("Buď přísný kritik.")
    assert '"approve_trade":true' in systems[1]
    assert "Nikdy nevracej action" in systems[1]
