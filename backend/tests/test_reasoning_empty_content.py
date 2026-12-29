"""Reasoning models returning empty content with finish_reason=length.

Regression for the custom-provider test failure
``Inferway returned empty content (model=qwen/..., finish_reason=length)``:
the connection test capped output at 64 tokens, reasoning consumed all
of them, and no visible answer ever appeared. Empty+length must retry
with a larger budget (never unchanged) across custom/preset providers,
OpenRouter and Anthropic, and only then fail with a named remedy.
Empty for other reasons (stop, refusal, error body) must not retry.
"""

from __future__ import annotations

import json

import pytest

from app.llm_router import router as router_module
from app.llm_router.router import LLMRouter

CUSTOM = {
    "provider": "custom-1a2b3c4d",
    "label": "Inferway",
    "base_url": "https://api.example.com/v1",
    "kind": "custom",
    "api_key": "k",
    "model": "qwen/qwen4-35b-a3b-uncensored",
}


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


def _install_sequence(monkeypatch, responses):
    """Fake httpx returning responses in order; last one repeats."""
    calls = []
    queue = list(responses)

    class SeqClient:
        def __init__(self, timeout=None, follow_redirects=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append({"url": url, "headers": headers, "json": json})
            return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(router_module.httpx, "AsyncClient", SeqClient)
    return calls


def _empty_length(model="qwen/qwen4-35b-a3b-uncensored", **message):
    return _FakeResponse(200, {
        "model": model,
        "choices": [{
            "message": {"content": "", **message},
            "finish_reason": "length",
        }],
        "usage": {"prompt_tokens": 12, "completion_tokens": 1024,
                  "total_tokens": 1036},
    })


def _ok(model="qwen/qwen4-35b-a3b-uncensored", content="OK"):
    return _FakeResponse(200, {
        "model": model,
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3,
                  "total_tokens": 15},
    })


def _budgets(calls):
    return [
        c["json"].get("max_tokens", c["json"].get("max_completion_tokens"))
        for c in calls
    ]


# --- the reported failure: custom provider connection test -------------------


@pytest.mark.asyncio
async def test_custom_provider_test_reasoning_model_passes_after_retry(monkeypatch):
    calls = _install_sequence(monkeypatch, [
        _empty_length(reasoning_content="thinking about OK for a long time"),
        _ok(),
    ])
    result = await LLMRouter().test_provider(dict(CUSTOM))
    assert result["ok"] is True
    assert result["model"] == "qwen/qwen4-35b-a3b-uncensored"
    # Not the old 64-token cap, and the retry raises the budget instead
    # of repeating the identical failing call.
    assert _budgets(calls) == [1024, 4096]
    assert "final answer" in calls[1]["json"]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_custom_provider_test_still_empty_names_remedy(monkeypatch):
    calls = _install_sequence(monkeypatch, [_empty_length()])
    result = await LLMRouter().test_provider(dict(CUSTOM))
    assert result["ok"] is False
    assert _budgets(calls) == [1024, 4096, 8192, 16384]
    detail = result["detail"]
    assert "Inferway" in detail
    assert "qwen/qwen4-35b-a3b-uncensored" in detail
    assert "finish_reason=length" in detail
    assert "16384" in detail
    assert "přemýšlení" in detail
    assert "bez reasoning/thinking" in detail


# --- general OpenAI-compatible calls ------------------------------------------


@pytest.mark.asyncio
async def test_call_empty_length_retries_larger_and_counts_usage(monkeypatch):
    calls = _install_sequence(monkeypatch, [_empty_length(model="m"), _ok(model="m", content='{"action":"HOLD"}')])
    sink = []
    ok, out, model = await LLMRouter()._call_openai_compatible(
        "custom-1a2b3c4d", "k", "m", "SYS", "USR",
        descriptor=dict(CUSTOM), usage_sink=sink,
    )
    assert ok and out == '{"action":"HOLD"}' and model == "m"
    assert _budgets(calls) == [4000, 8192]
    # Both attempts are real, billed calls and both are recorded.
    assert len(sink) == 2


@pytest.mark.asyncio
async def test_call_empty_length_from_reasoning_tokens_without_finish_reason(monkeypatch):
    first = _FakeResponse(200, {
        "model": "m",
        "choices": [{"message": {"content": None}, "finish_reason": None}],
        "usage": {"completion_tokens": 4000,
                  "completion_tokens_details": {"reasoning_tokens": 4000}},
    })
    calls = _install_sequence(monkeypatch, [first, _ok(model="m")])
    ok, out, _ = await LLMRouter()._call_openai_compatible(
        "groq", "k", "m", "SYS", "USR"
    )
    assert ok and out == "OK"
    assert _budgets(calls) == [4000, 8192]


@pytest.mark.parametrize(
    "payload",
    [
        {"model": "m", "choices": [{"message": {"content": "  "},
                                     "finish_reason": "stop"}]},
        {"model": "m", "choices": []},
        {"model": "m"},
    ],
)
@pytest.mark.asyncio
async def test_call_empty_without_length_does_not_retry(monkeypatch, payload):
    calls = _install_sequence(monkeypatch, [_FakeResponse(200, payload)])
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "groq", "k", "m", "SYS", "USR"
    )
    assert ok is False and len(calls) == 1
    assert "empty content" in reason and "model=m" in reason


@pytest.mark.asyncio
async def test_call_refusal_and_error_body_named_without_retry(monkeypatch):
    refusal = _FakeResponse(200, {
        "model": "m",
        "choices": [{"message": {"content": "", "refusal": "I cannot help"},
                     "finish_reason": "stop"}],
    })
    calls = _install_sequence(monkeypatch, [refusal])
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "groq", "k", "m", "SYS", "USR"
    )
    assert ok is False and len(calls) == 1 and "odmítl" in reason

    error_body = _FakeResponse(200, {
        "model": "m",
        "error": {"message": "model overloaded", "code": "overloaded"},
        "choices": [],
    })
    calls = _install_sequence(monkeypatch, [error_body])
    ok, _out, reason = await LLMRouter()._call_openai_compatible(
        "groq", "k", "m", "SYS", "USR"
    )
    assert ok is False and len(calls) == 1 and "model overloaded" in reason


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"model": "m", "choices": [{"message": {"content": [
            {"type": "reasoning", "text": "hidden"},
            {"type": "output_text", "text": "OK"},
        ]}, "finish_reason": "stop"}]}, "OK"),
        ({"model": "m", "choices": [{"text": "OK",
                                     "finish_reason": "stop"}]}, "OK"),
        ({"model": "m", "choices": [{"delta": {"content": "OK"},
                                     "finish_reason": "stop"}]}, "OK"),
        ({"model": "m", "output_text": "OK"}, "OK"),
    ],
)
@pytest.mark.asyncio
async def test_call_content_shapes(monkeypatch, payload, expected):
    _install_sequence(monkeypatch, [_FakeResponse(200, payload)])
    ok, out, _ = await LLMRouter()._call_openai_compatible(
        "groq", "k", "m", "SYS", "USR"
    )
    assert ok and out == expected


@pytest.mark.asyncio
async def test_length_retry_keeps_max_completion_tokens_adaptation(monkeypatch):
    calls = _install_sequence(monkeypatch, [
        _FakeResponse(400, text=(
            "Unsupported parameter: 'max_tokens' is not supported with "
            "this model. Use 'max_completion_tokens' instead."
        )),
        _empty_length(model="m"),
        _ok(model="m"),
    ])
    ok, out, _ = await LLMRouter()._call_openai_compatible(
        "openai", "k", "m", "SYS", "USR",
        descriptor={"label": "OpenAI", "base_url": "https://api.openai.com/v1",
                    "kind": "preset", "model": "m"},
        max_tokens=1024,
    )
    assert ok and out == "OK"
    assert "max_tokens" not in calls[1]["json"]
    assert calls[1]["json"]["max_completion_tokens"] == 1024
    assert calls[2]["json"]["max_completion_tokens"] == 4096


@pytest.mark.asyncio
async def test_raised_budget_over_model_cap_steps_down_to_named_cap(monkeypatch):
    calls = _install_sequence(monkeypatch, [
        _empty_length(model="m"),
        _FakeResponse(400, text="max_tokens must be <= 2048 for this model"),
        _ok(model="m"),
    ])
    ok, out, _ = await LLMRouter()._call_openai_compatible(
        "custom-1a2b3c4d", "k", "m", "SYS", "USR",
        descriptor=dict(CUSTOM), max_tokens=1024,
    )
    assert ok and out == "OK"
    assert _budgets(calls) == [1024, 4096, 2048]


# --- OpenRouter and Anthropic: same failure class ------------------------------


@pytest.mark.asyncio
async def test_openrouter_empty_length_retries_with_larger_budget(monkeypatch):
    calls = _install_sequence(monkeypatch, [
        _empty_length(model="some/reasoning"),
        _ok(model="some/reasoning", content='{"action":"HOLD"}'),
    ])
    ok, out, model = await LLMRouter()._call_openrouter_free(
        "k", "SYS", "USR", model="some/reasoning"
    )
    assert ok and out == '{"action":"HOLD"}' and model == "some/reasoning"
    assert _budgets(calls) == [4000, 8192]
    assert all(c["json"]["reasoning"] == {"exclude": True} for c in calls)


@pytest.mark.asyncio
async def test_anthropic_thinking_only_max_tokens_retries_larger(monkeypatch):
    thinking_only = _FakeResponse(200, {
        "model": "claude-test",
        "stop_reason": "max_tokens",
        "content": [{"type": "thinking", "thinking": "long hidden thought"}],
        "usage": {"input_tokens": 10, "output_tokens": 2048},
    })
    answer = _FakeResponse(200, {
        "model": "claude-test",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "OK"}],
        "usage": {"input_tokens": 10, "output_tokens": 2},
    })
    calls = _install_sequence(monkeypatch, [thinking_only, answer])
    ok, out, model = await LLMRouter()._call_anthropic("k", "claude-test", "SYS", "USR")
    assert ok and out == "OK" and model == "claude-test"
    assert _budgets(calls) == [2048, 4096]


@pytest.mark.asyncio
async def test_anthropic_empty_end_turn_named_without_retry(monkeypatch):
    empty = _FakeResponse(200, {
        "model": "claude-test",
        "stop_reason": "end_turn",
        "content": [],
        "usage": {"input_tokens": 10, "output_tokens": 0},
    })
    calls = _install_sequence(monkeypatch, [empty])
    ok, _out, reason = await LLMRouter()._call_anthropic("k", "claude-test", "SYS", "USR")
    assert ok is False and len(calls) == 1
    assert "empty content" in reason and "finish_reason=end_turn" in reason
