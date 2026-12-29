"""NVIDIA/Groq/z.ai providers + per-action model routing.

Covers: check without a key (named reason), chat/completions calls over a
mocked httpx (success, HTTP error with key redaction, empty content with
finish_reason, content parts), routing-chain resolution, fallback after a
failed primary in the pipeline, Devil's Advocate on a different provider
than the decision, generate_text action routing, the model-routing API
(GET/PUT + validation), credentials for the new providers, and the
migration-0008 column defaults.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agy_bridge.bridge import AgyUsageSnapshot
from app.api import routes as routes_module
from app.api.routes import (
    AgentSettingsRequest,
    CloneAgentRequest,
    CredentialUpsertRequest,
    ModelRoutingUpdateRequest,
    get_credentials_status,
    get_model_routing,
    update_model_routing,
    upsert_credential,
)
from app.db.crypto import encrypt_secret_dict
from app.db.models import (
    EncryptedCredential,
    MarketCache,
    QuotaUsageLog,
    TradeThesis,
    UserModelRouting,
    VirtualPosition,
)
from app.llm_router import router as router_module
from app.llm_router.router import (
    OPENAI_COMPATIBLE_PROVIDERS,
    LLMRouter,
    normalize_assignments,
    resolve_routing_chain,
)

SNAPSHOTS = {"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}}
HOLD = {"action": "HOLD", "journal_summary": "čekám"}
BUY = {
    "action": "BUY",
    "t212_ticker": "AAPL_US_EQ",
    "yf_ticker": "AAPL",
    "amount_czk": 300,
    "entry_price": 200.0,
    "stop_loss": 185.0,
    "take_profit": 230.0,
    "confidence": 0.8,
    "bull_case": ["silná"],
    "bear_case": ["drahá"],
    "journal_summary": "nákup",
}
REVIEW = {"approve_trade": True, "critical_flaws": [], "verdict_summary": "ok"}


async def _no_agy(_uid: str) -> AgyUsageSnapshot:
    return AgyUsageSnapshot(available=False, reason="not connected")


async def _add_credential(db, user, provider: str, payload: dict) -> None:
    db.add(
        EncryptedCredential(
            user_id=user.id,
            provider=provider,
            encrypted_payload=encrypt_secret_dict(payload),
        )
    )
    await db.commit()


async def _set_routing(db, user, assignments: dict, global_fallback=None) -> None:
    db.add(
        UserModelRouting(
            user_id=user.id,
            assignments=assignments,
            global_fallback=global_fallback or {},
        )
    )
    await db.commit()


# --- check: missing / present key -------------------------------------------


@pytest.mark.parametrize("provider", ["nvidia", "groq", "zai"])
@pytest.mark.asyncio
async def test_check_without_key_is_unavailable_with_named_reason(
    db_session, seeded_season, provider
):
    user, _season = seeded_season
    ok, reason, key, model = await LLMRouter().check_openai_compatible_allowed(
        db_session, user.id, provider
    )
    meta = OPENAI_COMPATIBLE_PROVIDERS[provider]
    assert ok is False and key is None
    assert meta["label"] in reason and "not configured" in reason
    assert meta["key_url"] in reason
    assert model == meta["default_model"]


@pytest.mark.parametrize(
    "provider,default_model",
    [
        ("nvidia", "z-ai/glm-5.3-flash"),
        ("groq", "openai/gpt-oss-120b"),
        ("zai", "glm-4.7-flash"),
    ],
)
@pytest.mark.asyncio
async def test_check_with_key_uses_credential_model_or_default(
    db_session, seeded_season, provider, default_model
):
    user, _season = seeded_season
    await _add_credential(db_session, user, provider, {"api_key": "k-1"})
    ok, reason, key, model = await LLMRouter().check_openai_compatible_allowed(
        db_session, user.id, provider
    )
    assert (ok, reason, key, model) == (True, "ok", "k-1", default_model)


@pytest.mark.asyncio
async def test_check_credential_model_wins_over_default(db_session, seeded_season):
    user, _season = seeded_season
    await _add_credential(
        db_session, user, "groq", {"api_key": "k", "model": "llama-custom"}
    )
    ok, _reason, _key, model = await LLMRouter().check_openai_compatible_allowed(
        db_session, user.id, "groq"
    )
    assert ok and model == "llama-custom"


# --- chat/completions call over mocked httpx ---------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or json.dumps(self._payload)

    def json(self) -> dict:
        return self._payload


def _install_fake_httpx(monkeypatch, response: _FakeResponse) -> list[dict]:
    calls: list[dict] = []

    class FakeClient:
        def __init__(self, timeout=None, follow_redirects=None):
            self.timeout = timeout
            self.follow_redirects = follow_redirects

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append({"url": url, "headers": headers, "json": json})
            return response

    monkeypatch.setattr(router_module.httpx, "AsyncClient", FakeClient)
    return calls


@pytest.mark.parametrize(
    "provider,endpoint",
    [
        ("nvidia", "https://integrate.api.nvidia.com/v1/chat/completions"),
        ("groq", "https://api.groq.com/openai/v1/chat/completions"),
        ("zai", "https://api.z.ai/api/paas/v4/chat/completions"),
    ],
)
@pytest.mark.asyncio
async def test_call_openai_compatible_success(monkeypatch, provider, endpoint):
    calls = _install_fake_httpx(
        monkeypatch,
        _FakeResponse(
            200,
            {
                "id": "chatcmpl-1",
                "model": "concrete-model",
                "choices": [
                    {"message": {"content": '{"action":"HOLD"}'}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        ),
    )
    ok, out, model = await LLMRouter()._call_openai_compatible(
        provider, "secret-key", "some-model", "SYS", "USR"
    )
    assert ok and out == '{"action":"HOLD"}' and model == "concrete-model"
    assert calls[0]["url"] == endpoint
    assert calls[0]["headers"]["Authorization"] == "Bearer secret-key"
    assert calls[0]["json"]["model"] == "some-model"
    assert calls[0]["json"]["messages"] == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "USR"},
    ]


@pytest.mark.asyncio
async def test_call_http_error_is_named_and_key_redacted(monkeypatch):
    _install_fake_httpx(
        monkeypatch,
        _FakeResponse(429, text="rate limited for key secret-key-123"),
    )
    ok, out, reason = await LLMRouter()._call_openai_compatible(
        "groq", "secret-key-123", "m", "SYS", "USR"
    )
    assert ok is False and out == ""
    assert reason.startswith("Groq HTTP 429")
    assert "secret-key-123" not in reason


@pytest.mark.asyncio
async def test_call_empty_content_names_finish_reason(monkeypatch):
    _install_fake_httpx(
        monkeypatch,
        _FakeResponse(
            200,
            {
                "model": "glm-4.7-flash",
                "choices": [
                    {"message": {"content": ""}, "finish_reason": "length"}
                ],
            },
        ),
    )
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "zai", "k", "", "SYS", "USR"
    )
    assert ok is False
    assert "empty content" in reason
    assert "model=glm-4.7-flash" in reason
    assert "finish_reason=length" in reason


@pytest.mark.asyncio
async def test_call_content_parts_and_missing_choices(monkeypatch):
    _install_fake_httpx(
        monkeypatch,
        _FakeResponse(
            200,
            {
                "model": "m",
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "ahoj "},
                                {"type": "text", "text": "světe"},
                            ]
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
    )
    ok, out, _model = await LLMRouter()._call_openai_compatible(
        "nvidia", "k", "m", "S", "U"
    )
    assert ok and out == "ahoj světe"

    _install_fake_httpx(monkeypatch, _FakeResponse(200, {"model": "m", "choices": []}))
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "nvidia", "k", "m", "S", "U"
    )
    assert ok is False and "empty content" in reason


# --- routing chain resolution -------------------------------------------------


def test_resolve_chain_order_and_dedupe():
    assignments = {
        "decision": {
            "primary": {"provider": "nvidia", "model": "big"},
            "fallback": {"provider": "groq", "model": ""},
        }
    }
    chain = resolve_routing_chain(
        "decision", assignments, {"provider": "zai", "model": ""},
        preferred_provider="openrouter", preferred_model="or-model",
    )
    assert [(c["provider"], c["model"], c["source"]) for c in chain] == [
        ("nvidia", "big", "assignment_primary"),
        ("groq", "", "assignment_fallback"),
        ("zai", "", "global_fallback"),
        ("openrouter", "or-model", "default_order"),
        ("agy", "", "default_order"),
        ("anthropic", "", "default_order"),
        # nvidia/groq/zai already in the chain with the same (empty) model
        # only where the model differs: nvidia:big vs nvidia:"" both stay.
        ("nvidia", "", "default_order"),
        ("openai", "", "default_order"),
        ("gemini", "", "default_order"),
        ("mistral", "", "default_order"),
        ("deepseek", "", "default_order"),
        ("xai", "", "default_order"),
        ("together", "", "default_order"),
        ("fireworks", "", "default_order"),
        ("cerebras", "", "default_order"),
    ]


def test_resolve_chain_auto_is_historical_order():
    chain = resolve_routing_chain("diary_narrative", None, None)
    assert [c["provider"] for c in chain] == [
        "agy", "anthropic", "openrouter", "nvidia", "groq", "zai",
        "openai", "gemini", "mistral", "deepseek", "xai", "together",
        "fireworks", "cerebras",
    ]
    assert all(c["source"] == "default_order" for c in chain)


def test_resolve_chain_preferred_first_and_unknown_provider_degrades_to_auto():
    assignments = {
        "decision": {"primary": {"provider": "bogus", "model": "x"}}
    }
    chain = resolve_routing_chain(
        "decision", assignments, None, preferred_provider="groq",
        preferred_model="fast",
    )
    assert chain[0] == {"provider": "groq", "model": "fast", "source": "default_order"}
    assert "bogus" not in [c["provider"] for c in chain]


def test_normalize_assignments_fills_all_actions():
    normalized = normalize_assignments({"decision": {"primary": {"provider": "zai"}}})
    assert set(normalized) == {
        "decision", "devil_advocate", "advisor", "diary_narrative", "post_mortem",
    }
    assert normalized["decision"]["primary"] == {"provider": "zai", "model": ""}
    assert normalized["diary_narrative"] == {
        "primary": {"provider": "auto", "model": ""},
        "fallback": {"provider": "auto", "model": ""},
    }


# --- pipeline: fallback + devil on another provider ---------------------------


@pytest.mark.asyncio
async def test_pipeline_falls_back_after_primary_failure(db_session, seeded_season):
    user, season = seeded_season
    await _add_credential(db_session, user, "nvidia", {"api_key": "nv-key"})
    await _add_credential(
        db_session, user, "groq", {"api_key": "gq-key", "model": "groq-cred-model"}
    )
    await _set_routing(
        db_session,
        user,
        {
            "decision": {
                "primary": {"provider": "nvidia", "model": "assignment-model"},
                "fallback": {"provider": "groq", "model": ""},
            }
        },
    )
    calls: list[tuple[str, str]] = []

    async def fake_compatible(provider, _key, model, _sys, _usr):
        calls.append((provider, model))
        if provider == "nvidia":
            return False, "", "NVIDIA HTTP 503: overloaded"
        return True, json.dumps(HOLD), "groq-concrete"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openai_compatible_fn=fake_compatible,
    )
    assert res.ok and res.provider == "groq" and res.model_used == "groq-concrete"
    # Assignment model for nvidia, credential model for groq.
    assert calls == [("nvidia", "assignment-model"), ("groq", "groq-cred-model")]
    fallback_events = [e for e in res.events if e["event"] == "PROVIDER_FALLBACK"]
    assert len(fallback_events) == 1
    assert fallback_events[0]["from_provider"] == "nvidia"
    assert fallback_events[0]["to_provider"] == "groq"
    assert "503" in fallback_events[0]["detail"]
    # Quota logged per actual call, including the failed primary.
    logs = (await db_session.execute(select(QuotaUsageLog))).scalars().all()
    assert sorted(log.provider for log in logs) == ["groq", "nvidia"]


@pytest.mark.asyncio
async def test_devil_advocate_uses_its_own_provider(db_session, seeded_season):
    user, season = seeded_season
    await _add_credential(db_session, user, "nvidia", {"api_key": "nv-key"})
    await _add_credential(db_session, user, "groq", {"api_key": "gq-key"})
    await _set_routing(
        db_session,
        user,
        {
            "decision": {"primary": {"provider": "nvidia", "model": ""}},
            "devil_advocate": {"primary": {"provider": "groq", "model": ""}},
            "advisor": {"primary": {"provider": "groq", "model": ""}},
        },
    )
    calls: list[str] = []

    async def fake_compatible(provider, _key, _model, sys_p, _usr):
        calls.append(provider)
        if "ĎÁBLOVA ADVOKÁTA" in sys_p:
            return True, json.dumps(REVIEW), f"{provider}-model"
        if "nestranný rádce" in sys_p:
            # Patch 8: this BUY (>=25 % budget, first purchase) makes
            # the advisor mandatory; groq is the different model.
            return True, json.dumps({
                "stance": "caution", "recommendation": "Menší pozice.",
                "reason": "Koncentrace.", "confidence": 0.6,
                "risks": ["FX"], "alternatives": ["Čekat"],
                "what_would_change_mind": "Pokles ceny",
            }), f"{provider}-model"
        return True, json.dumps(BUY), f"{provider}-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openai_compatible_fn=fake_compatible,
    )
    assert res.ok and res.provider == "nvidia"
    assert res.devil_provider == "groq"
    assert res.devil_advocate is not None and res.devil_advocate.approve_trade is True
    # decision, mandatory advisor (groq), revision, devil (groq)
    assert calls == ["nvidia", "groq", "nvidia", "groq"]
    assert res.advisor is not None and res.advisor["status"] == "advised"
    assert res.advisor["mandatory_reasons"]


@pytest.mark.asyncio
async def test_assigned_provider_without_key_falls_through_to_default(
    db_session, seeded_season
):
    user, season = seeded_season
    await _add_credential(db_session, user, "openrouter", {"api_key": "or-key"})
    await _set_routing(
        db_session,
        user,
        {"decision": {"primary": {"provider": "nvidia", "model": ""}}},
    )

    async def fake_openrouter(_key, _sys, _usr):
        return True, json.dumps(HOLD), "or-model"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=_no_agy, openrouter_fn=fake_openrouter,
    )
    assert res.ok and res.provider == "openrouter"
    nvidia_checks = [
        e for e in res.events
        if e["event"] == "PROVIDER_CHECK" and e.get("provider") == "nvidia"
    ]
    assert len(nvidia_checks) == 1
    assert "not configured" in nvidia_checks[0]["reason"]


@pytest.mark.asyncio
async def test_generate_text_uses_action_assignment(db_session, seeded_season):
    user, season = seeded_season
    await _add_credential(db_session, user, "groq", {"api_key": "gq-key"})
    await _add_credential(db_session, user, "zai", {"api_key": "zai-key"})
    await _set_routing(
        db_session,
        user,
        {
            "diary_narrative": {"primary": {"provider": "groq", "model": ""}},
            "post_mortem": {"primary": {"provider": "zai", "model": "glm-custom"}},
        },
    )
    calls: list[tuple[str, str]] = []

    async def fake_compatible(provider, _key, model, _sys, _usr):
        calls.append((provider, model))
        return True, json.dumps({"narrative": f"text od {provider}"}), f"{provider}-m"

    router = LLMRouter()
    ok, text, provider, model = await router.generate_text(
        db_session, season, "SYS", "USR",
        call_kind="diary_narrative",
        agy_usage_fn=_no_agy, openai_compatible_fn=fake_compatible,
    )
    assert (ok, text, provider, model) == (True, "text od groq", "groq", "groq-m")

    ok, text, provider, model = await router.generate_text(
        db_session, season, "SYS", "USR",
        call_kind="post_mortem",
        agy_usage_fn=_no_agy, openai_compatible_fn=fake_compatible,
    )
    assert (ok, provider) == (True, "zai")
    assert calls == [("groq", "openai/gpt-oss-120b"), ("zai", "glm-custom")]
    logs = (await db_session.execute(select(QuotaUsageLog))).scalars().all()
    assert sorted(log.provider for log in logs) == ["groq", "zai"]
    assert any("[diary_narrative]" in log.model_used for log in logs)
    assert any("[post_mortem]" in log.model_used for log in logs)


# --- credentials API for the new providers ------------------------------------


@pytest.mark.parametrize("provider", ["nvidia", "groq", "zai"])
def test_credential_payload_new_providers(provider):
    req = CredentialUpsertRequest(provider=provider, payload={"api_key": " k "})
    assert req.payload == {"api_key": "k", "model": ""}
    req = CredentialUpsertRequest(
        provider=provider, payload={"api_key": "k", "model": " custom "}
    )
    assert req.payload == {"api_key": "k", "model": "custom"}
    with pytest.raises(ValidationError):
        CredentialUpsertRequest(
            provider=provider, payload={"api_key": "k", "surprise": 1}
        )
    # Empty key = keep the stored one (model/price-only edit); the
    # endpoint rejects a first save without a key by name.
    req = CredentialUpsertRequest(provider=provider, payload={"api_key": "  "})
    assert req.payload == {"api_key": "", "model": ""}


@pytest.mark.asyncio
async def test_credentials_status_lists_new_providers(db_session, seeded_season):
    user, _season = seeded_season
    await upsert_credential(
        CredentialUpsertRequest(provider="nvidia", payload={"api_key": "nv"}),
        user=user, db=db_session,
    )
    status = await get_credentials_status(user=user, db=db_session)
    assert status["nvidia"]["configured"] is True
    assert status["groq"] == {"configured": False, "updated_at": None}
    assert status["zai"]["configured"] is False


def test_preferred_provider_literal_accepts_new_providers():
    assert AgentSettingsRequest(preferred_provider="zai").preferred_provider == "zai"
    assert (
        CloneAgentRequest(name="Agent X", preferred_provider="groq").preferred_provider
        == "groq"
    )
    with pytest.raises(ValidationError):
        AgentSettingsRequest(preferred_provider="bogus")


# --- model-routing API ----------------------------------------------------------


@pytest.fixture
def _agy_unavailable(monkeypatch):
    async def fake_usage(_uid):
        return AgyUsageSnapshot(available=False, reason="not connected")

    monkeypatch.setattr(routes_module, "get_agy_usage", fake_usage)


@pytest.mark.asyncio
async def test_model_routing_get_defaults_and_shape(
    db_session, seeded_season, _agy_unavailable
):
    user, _season = seeded_season
    await _add_credential(db_session, user, "groq", {"api_key": "gq"})
    body = await get_model_routing(user=user, db=db_session)
    assert set(body) == {"assignments", "global_fallback", "actions", "providers"}
    assert body["global_fallback"] == {"provider": "auto", "model": ""}
    assert [a["id"] for a in body["actions"]] == [
        "decision", "devil_advocate", "advisor", "diary_narrative", "post_mortem",
    ]
    for action in body["actions"]:
        assert action["label_cs"] and action["recommendation_cs"]
        assert action["recommended_providers"]
    assert body["assignments"]["decision"] == {
        "primary": {"provider": "auto", "model": ""},
        "fallback": {"provider": "auto", "model": ""},
    }
    providers = {p["id"]: p for p in body["providers"]}
    assert list(providers) == [
        "agy", "anthropic", "openrouter", "nvidia", "groq", "zai",
        "openai", "gemini", "mistral", "deepseek", "xai", "together",
        "fireworks", "cerebras", "ollama", "lmstudio",
    ]
    assert providers["groq"]["configured"] is True
    assert providers["groq"]["default_model"] == "openai/gpt-oss-120b"
    assert providers["groq"]["key_url"] == "https://console.groq.com/keys"
    assert providers["nvidia"]["configured"] is False
    assert providers["zai"]["default_model"] == "glm-4.7-flash"
    assert providers["agy"]["configured"] is False


@pytest.mark.asyncio
async def test_model_routing_put_then_get(db_session, seeded_season, _agy_unavailable):
    user, _season = seeded_season
    req = ModelRoutingUpdateRequest(
        assignments={
            "decision": {
                "primary": {"provider": "nvidia", "model": "big"},
                "fallback": {"provider": "groq", "model": ""},
            },
            "diary_narrative": {"primary": {"provider": "zai"}},
        },
        global_fallback={"provider": "openrouter", "model": ""},
    )
    body = await update_model_routing(req, user=user, db=db_session)
    assert body["assignments"]["decision"] == {
        "primary": {"provider": "nvidia", "model": "big"},
        "fallback": {"provider": "groq", "model": ""},
    }
    assert body["assignments"]["diary_narrative"]["primary"] == {
        "provider": "zai", "model": "",
    }
    # Missing actions reset to auto (PUT replaces the whole routing).
    assert body["assignments"]["post_mortem"]["primary"]["provider"] == "auto"
    assert body["global_fallback"] == {"provider": "openrouter", "model": ""}

    again = await get_model_routing(user=user, db=db_session)
    assert again["assignments"] == body["assignments"]
    assert again["global_fallback"] == body["global_fallback"]


def test_model_routing_validation():
    with pytest.raises(ValidationError):  # unknown provider
        ModelRoutingUpdateRequest(
            assignments={"decision": {"primary": {"provider": "bogus"}}}
        )
    with pytest.raises(ValidationError):  # unknown action
        ModelRoutingUpdateRequest(
            assignments={"trading": {"primary": {"provider": "groq"}}}
        )
    with pytest.raises(ValidationError):  # model too long
        ModelRoutingUpdateRequest(
            assignments={"decision": {"primary": {"provider": "groq", "model": "x" * 129}}}
        )
    with pytest.raises(ValidationError):  # extra field
        ModelRoutingUpdateRequest(assignments={}, surprise=True)
    with pytest.raises(ValidationError):  # extra field in a choice
        ModelRoutingUpdateRequest(
            assignments={"decision": {"primary": {"provider": "groq", "temperature": 1}}}
        )


# --- migration 0008 column defaults --------------------------------------------


@pytest.mark.asyncio
async def test_strategy_scanner_trailing_defaults(db_session, seeded_season):
    _user, season = seeded_season
    assert season.strategy == "balanced"
    assert season.scanner_enabled is True
    assert Decimal(season.scanner_threshold_pct) == Decimal("2.0")
    assert season.scanner_cooldown_minutes == 60
    assert season.trailing_enabled is True
    assert Decimal(season.trailing_pct) == Decimal("5.0")
    assert Decimal(season.trailing_activation_pct) == Decimal("3.0")

    position = VirtualPosition(
        season_id=season.id, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL"
    )
    thesis = TradeThesis(
        user_id=season.user_id, season_id=season.id, t212_ticker="",
        yf_ticker="", action="HOLD", entry_price=Decimal("0"),
        provider="groq", model_used="m",
    )
    cache = MarketCache(yf_ticker="MSFT", price=Decimal("400"))
    db_session.add_all([position, thesis, cache])
    await db_session.flush()
    assert position.strategy == "balanced" and position.highest_price is None
    assert thesis.strategy == "balanced"
    assert cache.volume is None and cache.avg_volume is None
    assert cache.price_history_json == []
