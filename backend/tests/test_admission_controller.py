from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.config import get_settings
from app.db.models import Monitor, PollTier, utcnow
from app.rate_limiter.admission import AdmissionController


@pytest.mark.asyncio
async def test_admission_controller_coalescing_and_80pct_cap(db_session, seeded_season):
    user, season = seeded_season
    settings = get_settings()
    ac = AdmissionController()

    # Fill user monitors up to exact 80% per-user cap (15 * 0.8 = 12)
    cap = int(settings.per_user_max_tickers * (settings.admission_max_utilization_pct / 100.0))
    for i in range(cap):
        db_session.add(
            Monitor(
                user_id=user.id,
                season_id=season.id,
                t212_ticker=f"T{i}_US_EQ",
                yf_ticker=f"T{i}",
                condition="price_below",
                threshold=Decimal("100"),
                poll_tier=PollTier.NORMAL.value,
                expires_at=utcnow() + timedelta(days=2),
            )
        )
    await db_session.commit()

    # Coalescing: adding another monitor on an ALREADY tracked ticker T0 is ALLOWED
    res_existing = await ac.check_monitor_admission(db_session, user.id, "T0", PollTier.NORMAL.value)
    assert res_existing.allowed is True

    # Adding a brand-new ticker beyond 80% cap -> HARD REJECT with RATE_LIMIT_BUDGET_EXCEEDED
    res_new = await ac.check_monitor_admission(db_session, user.id, "BRAND_NEW", PollTier.NORMAL.value)
    assert res_new.allowed is False
    assert res_new.error_code == "RATE_LIMIT_BUDGET_EXCEEDED"
    assert res_new.current_slots is not None
