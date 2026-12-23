import json
from decimal import Decimal

from app.agy_bridge.bridge import parse_agy_usage
from app.t212_guard.catalog import STARTER_CATALOG, starter_whitelist_entries, suggest_yfinance_ticker

REAL = json.dumps({
    "status": "SUCCESS", "duration_seconds": 0, "num_turns": 0,
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8791952133178711, "reset_time": "2026-12-30T22:16:37Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.92, "reset_time": "2026-12-23T18:11:05Z"},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"},
        ]},
    ]}},
})


def test_real_agy_usage_format_gemini_pool():
    snap = parse_agy_usage(REAL)
    assert snap.available
    assert snap.remaining_5h_pct == Decimal("92.00")
    assert snap.remaining_weekly_pct == Decimal("87.92")
    assert snap.window_5h_reset_at is not None
    assert snap.buckets["3p-weekly"]["reset_at"] is None  # epoch = unused


def test_weekly_only_plan_mirrors_weekly_not_zero():
    snap = parse_agy_usage(json.dumps({"command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.99, "reset_time": "2026-12-30T00:00:00Z"}]}]}}}))
    assert snap.available and snap.remaining_5h_pct == Decimal("99.00")


def test_unknown_format_fails_closed_not_zero():
    snap = parse_agy_usage('{"something": "else"}')
    assert not snap.available and "Unrecognized" in snap.reason


def test_catalog_expanded_starter_stays_small():
    assert len(STARTER_CATALOG) >= 60
    assert len(starter_whitelist_entries()) == 9
    assert suggest_yfinance_ticker("CEZ1_EQ", "CEZ", "CZK") == "CEZ.PR"
    assert suggest_yfinance_ticker("BRK.B_US_EQ", "BRK.B", "USD") == "BRK-B"
    assert suggest_yfinance_ticker("NESNs_EQ", "NESN", "CHF") == "NESN.SW"
