"""Decision-parser tolerance for shapes free models emit in production.

Same failure class as the agy envelope and the Devil's Advocate schema:
the model answered, but a null / text number / lower-case ticker made
Grounding Gate validation fail, burned the retry and hard-failed the run.
Tolerance must not weaken the gate itself: wrong ticker or a quoted
price far from the snapshot still fails.
"""
import json

import pytest

from app.llm_router.router import validate_grounding

SNAPSHOTS = {"AMZN": {"t212_ticker": "AMZN_US_EQ", "price": 200.0}}
WHITELIST = {"AMZN": "AMZN_US_EQ"}


def check(payload):
    return validate_grounding(json.dumps(payload), SNAPSHOTS, whitelist_by_yf=WHITELIST)


@pytest.mark.parametrize(
    "payload,field,expected",
    [
        # nulls where the contract says [] / "" / a default
        ({"action": "HOLD", "bull_case": None, "bear_case": None}, "bull_case", []),
        ({"action": "HOLD", "monitors_to_upsert": None, "wakeups_to_schedule": None},
         "wakeups_to_schedule", []),
        ({"action": "HOLD", "t212_ticker": None, "yf_ticker": None,
          "journal_summary": None, "invalidation_reason": None}, "journal_summary", ""),
        ({"action": "HOLD", "confidence": None}, "confidence", 0.5),
        ({"action": "HOLD", "horizon_days": None}, "horizon_days", 7),
        # numbers as text, Czech formats included
        ({"action": "HOLD", "confidence": "70%"}, "confidence", 0.7),
        ({"action": "HOLD", "confidence": "85"}, "confidence", 0.85),
        ({"action": "HOLD", "confidence": 150}, "confidence", 1.0),
        ({"action": "HOLD", "horizon_days": "14 dní"}, "horizon_days", 14),
        ({"action": "HOLD", "horizon_days": 365}, "horizon_days", 90),
        ({"action": "HOLD", "horizon_days": 0}, "horizon_days", 1),
        # bull/bear as list of objects
        ({"action": "HOLD", "bull_case": [{"point": "růst tržeb"}, "silná marže", None]},
         "bull_case", ["růst tržeb", "silná marže"]),
    ],
)
def test_tolerated_shapes(payload, field, expected):
    ok, decision, error = check(payload)
    assert ok, error
    assert getattr(decision, field) == expected


@pytest.mark.parametrize(
    "payload,field,expected",
    [
        ({"action": "BUY", "yf_ticker": "AMZN", "t212_ticker": "AMZN_US_EQ",
          "entry_price": 200, "amount_czk": "500 Kč"}, "amount_czk", 500.0),
        ({"action": "BUY", "yf_ticker": "AMZN", "t212_ticker": "AMZN_US_EQ",
          "entry_price": "200,5"}, "entry_price", 200.5),
        ({"action": "BUY", "yf_ticker": "amzn", "t212_ticker": "amzn_us_eq",
          "entry_price": 200}, "yf_ticker", "AMZN"),
        ({"action": "SELL", "yf_ticker": "AMZN", "t212_ticker": "AMZN_US_EQ",
          "entry_price": 200, "sell_quantity": "0,5"}, "sell_quantity", 0.5),
    ],
)
def test_tolerated_trade_shapes(payload, field, expected):
    ok, decision, error = check(payload)
    assert ok, error
    assert getattr(decision, field) == expected


@pytest.mark.parametrize(
    "payload",
    [
        {"yf_ticker": "AMZN"},  # no action at all
        {"action": "LONG", "yf_ticker": "AMZN", "t212_ticker": "AMZN_US_EQ",
         "entry_price": 200},  # unknown action is not invented into BUY
        {"action": "BUY", "yf_ticker": "AMZN", "t212_ticker": "MSFT_US_EQ",
         "entry_price": 200},  # wrong instrument still fails the gate
        {"action": "BUY", "yf_ticker": "AMZN", "t212_ticker": "AMZN_US_EQ",
         "entry_price": 150},  # quoted price far from snapshot still fails
        {"action": "BUY", "yf_ticker": "AMZN", "t212_ticker": "AMZN_US_EQ",
         "entry_price": "nevím"},  # unparseable number is not invented
        {"action": "BUY", "yf_ticker": "TSLA", "t212_ticker": "TSLA_US_EQ",
         "entry_price": 200},  # ticker outside snapshot/whitelist
    ],
)
def test_gate_still_rejects(payload):
    ok, decision, error = check(payload)
    assert not ok
    assert decision is None
    assert error
