"""Regression: agy --output-format json envelope must not reach the gate.

David's 2026-12-23 log: every agy attempt hard-failed grounding with
"action: Field required, input_value={'conversation_id': ..., 
'total_tokens': 23085}" — the envelope was validated as the decision.
The decision lives in structured_output (with --json-schema) or
serialized in response.
"""
import json

from app.agy_bridge.bridge import unwrap_agy_envelope
from app.llm_router.router import validate_grounding

DECISION = {
    "action": "HOLD",
    "bull_case": ["hotovost"],
    "bear_case": ["bez dat"],
    "confidence": 0.9,
    "journal_summary": "držím",
}


def _envelope(**overrides):
    env = {
        "conversation_id": "9d82abcd-0000-4000-8000-000000000000",
        "status": "SUCCESS",
        "response": json.dumps(DECISION),
        "structured_output": DECISION,
        "duration_seconds": 60.4,
        "num_turns": 1,
        "usage": {"input_tokens": 20000, "output_tokens": 3085, "total_tokens": 23085},
    }
    env.update(overrides)
    return json.dumps(env)


def test_unwrap_prefers_structured_output():
    ok, payload = unwrap_agy_envelope(_envelope())
    assert ok
    assert json.loads(payload)["action"] == "HOLD"


def test_unwrap_falls_back_to_response_string():
    env = json.loads(_envelope())
    del env["structured_output"]
    ok, payload = unwrap_agy_envelope(json.dumps(env))
    assert ok
    assert json.loads(payload)["action"] == "HOLD"


def test_unwrap_error_envelope_fails_with_reason():
    ok, payload = unwrap_agy_envelope(
        _envelope(status="ERROR", error="quota exhausted", structured_output=None, response="")
    )
    assert not ok
    assert "quota" in payload


def test_unwrap_plain_decision_passes_through():
    ok, payload = unwrap_agy_envelope(json.dumps(DECISION))
    assert ok
    assert json.loads(payload)["action"] == "HOLD"


def test_grounding_gate_accepts_envelope_directly():
    ok, decision, notes = validate_grounding(_envelope(), {})
    assert ok, notes
    assert decision is not None and decision.action == "HOLD"


def test_grounding_gate_accepts_envelope_response_only():
    env = json.loads(_envelope())
    del env["structured_output"]
    ok, decision, notes = validate_grounding(json.dumps(env), {})
    assert ok, notes
    assert decision is not None and decision.action == "HOLD"
