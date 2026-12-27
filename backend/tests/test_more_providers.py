"""More API providers: presets, local servers, custom providers.

Covers: preset registry endpoints, missing-key named reasons, local
providers without a key, custom provider CRUD + encrypted storage,
routing chain with custom/local ids, model list parsing shapes
({data:[{id}]}, bare list, {models:[...]}, garbage, empty), test
button success/failure with key redaction, base-URL normalization and
SSRF rules (metadata/link-local blocked, private/loopback allowed for
the owner's own server, redirects never followed).
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api import routes as routes_module
from app.api.routes import (
    CredentialUpsertRequest,
    CustomProviderRequest,
    ModelRoutingUpdateRequest,
    ProviderProbeRequest,
    create_custom_provider,
    get_credentials_status,
    get_model_routing,
    list_models_for_provider,
    test_model_provider as probe_test_endpoint,
    update_custom_provider,
    update_model_routing,
    upsert_credential,
)
from app.db.crypto import decrypt_secret_dict, encrypt_secret_dict
from app.db.models import EncryptedCredential
from app.llm_router import router as router_module
from app.llm_router.router import (
    LOCAL_PROVIDERS,
    OPENAI_COMPATIBLE_PROVIDERS,
    LLMRouter,
    is_known_provider,
    normalize_model_choice,
    normalize_provider_base_url,
    resolve_routing_chain,
)

PRESETS = [
    "openai", "gemini", "mistral", "deepseek",
    "xai", "together", "fireworks", "cerebras",
]


async def _add_credential(db, user, provider: str, payload: dict) -> None:
    db.add(
        EncryptedCredential(
            user_id=user.id,
            provider=provider,
            encrypted_payload=encrypt_secret_dict(payload),
        )
    )
    await db.commit()


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


def _install_fake_httpx(monkeypatch, *, post=None, get=None):
    calls = []

    class FakeClient:
        def __init__(self, timeout=None, follow_redirects=None):
            self.timeout = timeout
            self.follow_redirects = follow_redirects

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append({"method": "POST", "url": url, "headers": headers,
                          "json": json, "follow_redirects": self.follow_redirects})
            return post

        async def get(self, url, headers=None):
            calls.append({"method": "GET", "url": url, "headers": headers,
                          "follow_redirects": self.follow_redirects})
            return get

    monkeypatch.setattr(router_module.httpx, "AsyncClient", FakeClient)
    return calls


# --- registry ----------------------------------------------------------------


@pytest.mark.parametrize(
    "provider,base_url",
    [
        ("openai", "https://api.openai.com/v1"),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
        ("mistral", "https://api.mistral.ai/v1"),
        ("deepseek", "https://api.deepseek.com"),
        ("xai", "https://api.x.ai/v1"),
        ("together", "https://api.together.ai/v1"),
        ("fireworks", "https://api.fireworks.ai/inference/v1"),
        ("cerebras", "https://api.cerebras.ai/v1"),
        ("ollama", "http://localhost:11434/v1"),
        ("lmstudio", "http://localhost:1234/v1"),
    ],
)
def test_registry_base_urls(provider, base_url):
    assert OPENAI_COMPATIBLE_PROVIDERS[provider]["base_url"] == base_url
    assert is_known_provider(provider)


def test_custom_provider_id_pattern():
    assert is_known_provider("custom-1a2b3c4d")
    assert not is_known_provider("custom-XYZ")
    assert not is_known_provider("custom-1a2b3c4d5e")
    assert not is_known_provider("evil")
    assert normalize_model_choice(
        {"provider": "custom-1a2b3c4d", "model": "m"}
    ) == {"provider": "custom-1a2b3c4d", "model": "m"}
    assert normalize_model_choice({"provider": "evil", "model": "m"})["provider"] == "auto"


@pytest.mark.parametrize("provider", PRESETS)
@pytest.mark.asyncio
async def test_preset_without_key_named_reason(db_session, seeded_season, provider):
    user, _season = seeded_season
    ok, reason, key, model = await LLMRouter().check_openai_compatible_allowed(
        db_session, user.id, provider
    )
    meta = OPENAI_COMPATIBLE_PROVIDERS[provider]
    assert ok is False and key is None
    assert meta["label"] in reason and "not configured" in reason
    assert model == meta["default_model"]


@pytest.mark.asyncio
async def test_preset_call_uses_base_url_and_bearer(monkeypatch, db_session, seeded_season):
    user, _season = seeded_season
    await _add_credential(db_session, user, "deepseek", {"api_key": "k-9"})
    descriptor = await LLMRouter().resolve_provider_descriptor(
        db_session, user.id, "deepseek"
    )
    assert descriptor["allowed"] and descriptor["model"] == "deepseek-flash"
    calls = _install_fake_httpx(
        monkeypatch,
        post=_FakeResponse(200, {
            "model": "deepseek-flash",
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        }),
    )
    ok, out, _model = await LLMRouter()._call_openai_compatible(
        "deepseek", "k-9", "", "SYS", "USR", descriptor=descriptor
    )
    assert ok and out == "OK"
    assert calls[0]["url"] == "https://api.deepseek.com/chat/completions"
    assert calls[0]["headers"]["Authorization"] == "Bearer k-9"
    assert calls[0]["follow_redirects"] is False


# --- local providers -----------------------------------------------------------


@pytest.mark.parametrize("provider", ["ollama", "lmstudio"])
@pytest.mark.asyncio
async def test_local_without_model_named_reason(db_session, seeded_season, provider):
    user, _season = seeded_season
    descriptor = await LLMRouter().resolve_provider_descriptor(
        db_session, user.id, provider
    )
    assert descriptor["allowed"] is False
    assert "model" in descriptor["reason"]


@pytest.mark.asyncio
async def test_local_call_without_key(monkeypatch, db_session, seeded_season):
    user, _season = seeded_season
    await _add_credential(
        db_session, user, "ollama",
        {"base_url": "http://192.168.1.50:11434/v1", "model": "llama3.1:8b"},
    )
    descriptor = await LLMRouter().resolve_provider_descriptor(
        db_session, user.id, "ollama"
    )
    assert descriptor["allowed"] and descriptor["api_key"] == ""
    calls = _install_fake_httpx(
        monkeypatch,
        post=_FakeResponse(200, {
            "model": "llama3.1:8b",
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        }),
    )
    ok, out, _ = await LLMRouter()._call_openai_compatible(
        "ollama", None, "", "SYS", "USR", descriptor=descriptor
    )
    assert ok and out == "OK"
    assert calls[0]["url"] == "http://192.168.1.50:11434/v1/chat/completions"
    assert "Authorization" not in calls[0]["headers"]


@pytest.mark.asyncio
async def test_local_unreachable_named(monkeypatch, db_session, seeded_season):
    user, _season = seeded_season
    await _add_credential(
        db_session, user, "lmstudio", {"model": "qwen2.5-7b"}
    )
    descriptor = await LLMRouter().resolve_provider_descriptor(
        db_session, user.id, "lmstudio"
    )

    class BoomClient:
        def __init__(self, timeout=None, follow_redirects=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            raise ConnectionError("connection refused")

    monkeypatch.setattr(router_module.httpx, "AsyncClient", BoomClient)
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "lmstudio", None, "", "SYS", "USR", descriptor=descriptor
    )
    assert ok is False and "LM Studio" in reason and "refused" in reason


# --- base URL normalization + SSRF --------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://api.example.com/v1/", "https://api.example.com/v1"),
        ("https://api.example.com/v1/chat/completions", "https://api.example.com/v1"),
        ("https://api.example.com/v1/models", "https://api.example.com/v1"),
        ("http://localhost:11434/v1", "http://localhost:11434/v1"),
        ("http://127.0.0.1:1234/v1", "http://127.0.0.1:1234/v1"),
        ("http://192.168.1.50:11434/v1", "http://192.168.1.50:11434/v1"),
        ("http://[::1]:11434/v1", "http://[::1]:11434/v1"),
    ],
)
def test_normalize_base_url_ok(raw, expected):
    assert normalize_provider_base_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://api.example.com/v1",
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?key=secret",
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1",
        "http://100.100.100.200/latest",
        "http://0.0.0.0:11434/v1",
        "not a url",
        "",
    ],
)
def test_normalize_base_url_blocked(raw):
    with pytest.raises(ValueError):
        normalize_provider_base_url(raw)


@pytest.mark.asyncio
async def test_redirect_not_followed(monkeypatch):
    calls = _install_fake_httpx(monkeypatch, post=_FakeResponse(302, text=""))
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "custom-1a2b3c4d", "k", "m", "SYS", "USR",
        descriptor={
            "label": "Můj", "base_url": "https://api.example.com/v1",
            "kind": "custom", "model": "m",
        },
    )
    assert ok is False and "přesměrování" in reason
    assert calls[0]["follow_redirects"] is False


# --- model list parsing ---------------------------------------------------------


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"data": [{"id": "a"}, {"id": "b"}]}, ["a", "b"]),
        ([{"id": "x"}, {"id": "y"}], ["x", "y"]),
        ({"models": [{"id": "m1"}, {"key": "m2"}]}, ["m1", "m2"]),
        ({"data": [{"id": "a"}, {"id": "a"}, {"id": ""}, "plain"]}, ["a", "plain"]),
    ],
)
@pytest.mark.asyncio
async def test_list_models_shapes(monkeypatch, payload, expected):
    _install_fake_httpx(monkeypatch, get=_FakeResponse(200, payload))
    ok, models, error = await LLMRouter().list_provider_models(
        {"label": "X", "base_url": "https://api.example.com/v1",
         "kind": "preset", "api_key": "k"}
    )
    assert ok and models == expected and error == ""


@pytest.mark.parametrize(
    "payload",
    [{"unexpected": True}, {"data": []}, {"data": [{"no_id": 1}]}],
)
@pytest.mark.asyncio
async def test_list_models_unusable_named(monkeypatch, payload):
    _install_fake_httpx(monkeypatch, get=_FakeResponse(200, payload))
    ok, models, error = await LLMRouter().list_provider_models(
        {"label": "X", "base_url": "https://api.example.com/v1",
         "kind": "preset", "api_key": "k"}
    )
    assert ok is False and models == [] and error


@pytest.mark.asyncio
async def test_list_models_http_error_redacts_key(monkeypatch):
    _install_fake_httpx(
        monkeypatch, get=_FakeResponse(401, text="bad key secret-123")
    )
    ok, _models, error = await LLMRouter().list_provider_models(
        {"label": "X", "base_url": "https://api.example.com/v1",
         "kind": "preset", "api_key": "secret-123"}
    )
    assert ok is False and "401" in error and "secret-123" not in error


# --- test button ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_success_and_failure(monkeypatch):
    _install_fake_httpx(
        monkeypatch,
        post=_FakeResponse(200, {
            "model": "m-1",
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        }),
    )
    result = await LLMRouter().test_provider(
        {"provider": "openai", "label": "OpenAI",
         "base_url": "https://api.openai.com/v1", "kind": "preset",
         "api_key": "k", "model": "m-1"}
    )
    assert result["ok"] and result["model"] == "m-1"

    _install_fake_httpx(monkeypatch, post=_FakeResponse(401, text="nope k"))
    result = await LLMRouter().test_provider(
        {"provider": "openai", "label": "OpenAI",
         "base_url": "https://api.openai.com/v1", "kind": "preset",
         "api_key": "k", "model": "m-1"}
    )
    assert result["ok"] is False and "401" in result["detail"]


# --- custom provider CRUD + routing ----------------------------------------------


@pytest.mark.asyncio
async def test_custom_provider_crud_and_encryption(db_session, seeded_season):
    user, _season = seeded_season
    created = await create_custom_provider(
        CustomProviderRequest(
            label="Můj server",
            base_url="http://192.168.1.50:8080/v1/chat/completions",
            api_key="super-secret",
            model="my-model",
        ),
        user=user, db=db_session,
    )
    assert created["kind"] == "custom" and created["label"] == "Můj server"
    assert created["base_url"] == "http://192.168.1.50:8080/v1"
    assert "super-secret" not in json.dumps(created)

    cred = (
        await db_session.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.provider == created["id"]
            )
        )
    ).scalar_one()
    assert "super-secret" not in cred.encrypted_payload
    assert decrypt_secret_dict(cred.encrypted_payload)["api_key"] == "super-secret"

    # Empty key on edit keeps the stored one.
    updated = await update_custom_provider(
        created["id"],
        CustomProviderRequest(
            label="Můj server 2",
            base_url="http://192.168.1.50:8080/v1",
            api_key="",
            model="other-model",
        ),
        user=user, db=db_session,
    )
    assert updated["label"] == "Můj server 2" and updated["model"] == "other-model"
    await db_session.refresh(cred)
    assert decrypt_secret_dict(cred.encrypted_payload)["api_key"] == "super-secret"

    routing = await get_model_routing(user=user, db=db_session)
    ids = [p["id"] for p in routing["providers"]]
    assert created["id"] in ids and "ollama" in ids and "openai" in ids

    status = await get_credentials_status(user=user, db=db_session)
    assert status[created["id"]]["configured"] is True
    assert status["cerebras"]["configured"] is False


@pytest.mark.asyncio
async def test_routing_accepts_custom_and_local(db_session, seeded_season):
    user, _season = seeded_season
    created = await create_custom_provider(
        CustomProviderRequest(
            label="Lokál", base_url="http://localhost:9999/v1", model="m"
        ),
        user=user, db=db_session,
    )
    saved = await update_model_routing(
        ModelRoutingUpdateRequest(
            assignments={
                "decision": {
                    "primary": {"provider": created["id"], "model": "m"},
                    "fallback": {"provider": "ollama", "model": "llama3.1:8b"},
                }
            },
            global_fallback={"provider": "cerebras", "model": ""},
        ),
        user=user, db=db_session,
    )
    assert saved["assignments"]["decision"]["primary"]["provider"] == created["id"]
    chain = resolve_routing_chain(
        "decision", saved["assignments"], saved["global_fallback"]
    )
    assert [c["provider"] for c in chain[:3]] == [created["id"], "ollama", "cerebras"]
    # Local/custom are not in the default tail.
    assert "lmstudio" not in [c["provider"] for c in chain]


def test_routing_rejects_unknown_provider():
    with pytest.raises(ValidationError):
        ModelRoutingUpdateRequest(
            assignments={"decision": {"primary": {"provider": "evil"}}}
        )
    with pytest.raises(ValidationError):
        ProviderProbeRequest(provider="evil")
    with pytest.raises(ValidationError):
        CustomProviderRequest(
            label="X", base_url="http://169.254.169.254/v1"
        )


@pytest.mark.asyncio
async def test_credentials_for_preset_and_local(db_session, seeded_season):
    user, _season = seeded_season
    await upsert_credential(
        CredentialUpsertRequest(
            provider="mistral", payload={"api_key": "k", "model": "mistral-large"}
        ),
        user=user, db=db_session,
    )
    await upsert_credential(
        CredentialUpsertRequest(
            provider="ollama",
            payload={"base_url": "http://localhost:11434/v1", "model": "llama3.1:8b"},
        ),
        user=user, db=db_session,
    )
    descriptor = await LLMRouter().resolve_provider_descriptor(
        db_session, user.id, "ollama"
    )
    assert descriptor["allowed"] and descriptor["model"] == "llama3.1:8b"
    with pytest.raises(ValidationError):
        CredentialUpsertRequest(provider="evil", payload={"api_key": "k"})


@pytest.mark.asyncio
async def test_probe_endpoints_with_unsaved_values(
    monkeypatch, db_session, seeded_season
):
    user, _season = seeded_season
    _install_fake_httpx(
        monkeypatch,
        get=_FakeResponse(200, {"data": [{"id": "a"}, {"id": "b"}]}),
        post=_FakeResponse(200, {
            "model": "a",
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        }),
    )
    req = ProviderProbeRequest(
        provider="custom-00000000", label="Nový",
        base_url="https://api.example.com/v1", api_key="k", model="a",
    )
    models = await list_models_for_provider(req, user=user, db=db_session)
    assert models["ok"] and models["models"] == ["a", "b"]
    result = await probe_test_endpoint(req, user=user, db=db_session)
    assert result["ok"] and result["model"] == "a"
    # Nothing was stored by probing.
    creds = (
        await db_session.execute(select(EncryptedCredential))
    ).scalars().all()
    assert creds == []


@pytest.mark.asyncio
async def test_probe_without_model_named(db_session, seeded_season):
    user, _season = seeded_season
    result = await probe_test_endpoint(
        ProviderProbeRequest(provider="ollama"),
        user=user, db=db_session,
    )
    assert result["ok"] is False and "model" in result["detail"]


@pytest.mark.parametrize(
    "error_text,check",
    [
        (
            "Unsupported parameter: 'max_tokens' is not supported with this "
            "model. Use 'max_completion_tokens' instead.",
            lambda p: "max_tokens" not in p and p["max_completion_tokens"] == 4000,
        ),
        (
            "Unsupported value: 'temperature' does not support 0.2 with this model.",
            lambda p: "temperature" not in p,
        ),
    ],
)
@pytest.mark.asyncio
async def test_call_adapts_rejected_parameters(monkeypatch, error_text, check):
    responses = [
        _FakeResponse(400, text=error_text),
        _FakeResponse(200, {
            "model": "m",
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        }),
    ]
    calls = []

    class SeqClient:
        def __init__(self, timeout=None, follow_redirects=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(json)
            return responses.pop(0)

    monkeypatch.setattr(router_module.httpx, "AsyncClient", SeqClient)
    ok, out, _ = await LLMRouter()._call_openai_compatible(
        "openai", "k", "m", "SYS", "USR",
        descriptor={"label": "OpenAI", "base_url": "https://api.openai.com/v1",
                    "kind": "preset", "model": "m"},
    )
    assert ok and out == "OK" and len(calls) == 2 and check(calls[1])
