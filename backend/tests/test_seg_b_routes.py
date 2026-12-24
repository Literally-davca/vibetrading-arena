"""Segment B fixes: per-user prompts, season limit, pause/unpause state
machine, OIDC e-mail pairing, input validation, catalog/credential guards."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes import (
    CreateSeasonRequest,
    CredentialUpsertRequest,
    PromptVersionCreateRequest,
    QuotaPolicyUpdateRequest,
    WhitelistAddRequest,
    create_prompt_version,
    create_season,
    delete_credential,
    delete_monitor,
    delete_season,
    emergency_pause,
    list_prompt_versions,
    trigger_t212_catalog_sync,
    upsert_credential,
)
from app.auth.oidc import _get_or_create_user
from app.db.models import (
    Monitor,
    PromptVersion,
    SeasonStatus,
    User,
    VirtualPosition,
    utcnow,
)

PROMPT = {
    "system_prompt": "system prompt text",
    "bootstrap_prompt": "bootstrap prompt text",
    "devil_advocate_prompt": "devil advocate prompt text",
}


async def _make_user(db: AsyncSession, sub: str, email: str) -> User:
    user = User(oidc_sub=sub, email=email, display_name=sub)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


# --- 4: per-user prompt versions -------------------------------------------

async def test_prompt_v1_tag_is_reserved(db_session: AsyncSession):
    user = await _make_user(db_session, "sub-a", "a@example.com")
    with pytest.raises(HTTPException) as exc:
        await create_prompt_version(
            PromptVersionCreateRequest(version_tag="v1", **PROMPT), user=user, db=db_session
        )
    assert exc.value.status_code == 403


async def test_prompts_are_per_user_and_system_seed_is_shared(db_session: AsyncSession):
    alice = await _make_user(db_session, "sub-alice", "alice@example.com")
    bob = await _make_user(db_session, "sub-bob", "bob@example.com")

    await create_prompt_version(
        PromptVersionCreateRequest(version_tag="v2", **PROMPT), user=alice, db=db_session
    )
    # Same tag for another user is fine (unique is per-user, not global).
    await create_prompt_version(
        PromptVersionCreateRequest(version_tag="v2", **PROMPT), user=bob, db=db_session
    )
    # Own duplicate conflicts.
    with pytest.raises(HTTPException) as exc:
        await create_prompt_version(
            PromptVersionCreateRequest(version_tag="v2", **PROMPT), user=alice, db=db_session
        )
    assert exc.value.status_code == 409

    alice_tags = {(p["version_tag"], p["is_system"]) for p in await list_prompt_versions(alice, db_session)}
    assert ("v1", True) in alice_tags  # system seed readable by everyone
    assert ("v2", False) in alice_tags

    rows = (await db_session.execute(select(PromptVersion))).scalars().all()
    assert {r.user_id for r in rows if r.version_tag == "v2"} == {alice.id, bob.id}
    assert all(r.user_id is None for r in rows if r.version_tag == "v1")


# --- 11: up to 3 active/paused agents per user (multi-agent) ----------------

async def test_up_to_three_active_agents_then_409(seeded_season, db_session: AsyncSession):
    user, _season = seeded_season  # fixture season is active (agent 1)
    await create_season(CreateSeasonRequest(name="Second arena"), user=user, db=db_session)
    await create_season(CreateSeasonRequest(name="Third arena"), user=user, db=db_session)
    with pytest.raises(HTTPException) as exc:
        await create_season(CreateSeasonRequest(name="Fourth arena"), user=user, db=db_session)
    assert exc.value.status_code == 409


async def test_new_season_allowed_after_previous_completed(seeded_season, db_session: AsyncSession):
    user, season = seeded_season
    season.status = SeasonStatus.COMPLETED.value
    await db_session.commit()
    hud = await create_season(CreateSeasonRequest(name="Next arena"), user=user, db=db_session)
    assert hud["status"] == SeasonStatus.ACTIVE.value


# --- 9: emergency pause / unpause -------------------------------------------

async def test_unpause_completed_season_is_409(seeded_season, db_session: AsyncSession):
    user, season = seeded_season
    season.status = SeasonStatus.COMPLETED.value
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await emergency_pause(season.id, paused=False, user=user, db=db_session)
    assert exc.value.status_code == 409
    await db_session.refresh(season)
    assert season.status == SeasonStatus.COMPLETED.value


async def test_unpause_kill_switched_and_pause_completed_are_409(seeded_season, db_session: AsyncSession):
    user, season = seeded_season
    season.status = SeasonStatus.KILL_SWITCHED.value
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await emergency_pause(season.id, paused=False, user=user, db=db_session)
    assert exc.value.status_code == 409

    season.status = SeasonStatus.COMPLETED.value
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await emergency_pause(season.id, paused=True, user=user, db=db_session)
    assert exc.value.status_code == 409


async def test_pause_keeps_monitors_and_unpause_reactivates_sl_tp(seeded_season, db_session: AsyncSession):
    user, season = seeded_season
    now = utcnow()
    db_session.add(
        VirtualPosition(
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            quantity=Decimal("1"),
            avg_entry_price=Decimal("200"),
            currency="USD",
            stop_loss=Decimal("180"),
            take_profit=Decimal("240"),
        )
    )
    # SL monitor switched off by an old-style pause; no TP monitor at all.
    db_session.add(
        Monitor(
            user_id=user.id,
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            condition="auto_sl",
            threshold=Decimal("170"),
            expires_at=now + timedelta(days=1),
            is_active=False,
        )
    )
    await db_session.commit()

    res = await emergency_pause(season.id, paused=True, user=user, db=db_session)
    assert res["status"] == SeasonStatus.PAUSED.value

    res = await emergency_pause(season.id, paused=False, user=user, db=db_session)
    assert res["status"] == SeasonStatus.ACTIVE.value

    monitors = (
        await db_session.execute(select(Monitor).where(Monitor.season_id == season.id))
    ).scalars().all()
    by_condition = {m.condition: m for m in monitors}
    assert by_condition["auto_sl"].is_active is True
    assert Decimal(by_condition["auto_sl"].threshold) == Decimal("180")
    assert by_condition["auto_tp"].is_active is True
    assert Decimal(by_condition["auto_tp"].threshold) == Decimal("240")


# --- 19: OIDC pairing requires email_verified --------------------------------

async def test_oidc_email_pairing_requires_verified_email(db_session: AsyncSession):
    existing = await _make_user(db_session, "sub-old", "victim@example.com")

    with pytest.raises(HTTPException) as exc:
        await _get_or_create_user(
            db_session, "sub-attacker", "victim@example.com", "Attacker", email_verified=False
        )
    assert exc.value.status_code == 409
    await db_session.refresh(existing)
    assert existing.oidc_sub == "sub-old"  # never overwritten without verification

    paired = await _get_or_create_user(
        db_session, "sub-new", "victim@example.com", "Victim", email_verified=True
    )
    assert paired.id == existing.id
    assert paired.oidc_sub == "sub-new"


async def test_oidc_sub_email_conflict_is_409_not_500(db_session: AsyncSession):
    await _make_user(db_session, "sub-a", "a@example.com")
    await _make_user(db_session, "sub-b", "b@example.com")
    with pytest.raises(HTTPException) as exc:
        await _get_or_create_user(
            db_session, "sub-a", "b@example.com", "A", email_verified=True
        )
    assert exc.value.status_code == 409


# --- input validation --------------------------------------------------------

def test_negative_percentages_rejected():
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", max_drawdown_pct=Decimal("-5"))
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", max_position_pct=Decimal("150"))
    with pytest.raises(ValidationError):
        QuotaPolicyUpdateRequest(floor_5h_pct=Decimal("-1"))


def test_unlocked_user_shares_range():
    with pytest.raises(ValidationError):
        WhitelistAddRequest(
            t212_ticker="AAPL_US_EQ", yf_ticker="AAPL", unlocked_user_shares=Decimal("-1")
        )


def test_rss_feed_url_validation():
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", rss_feeds=["file:///etc/passwd"])
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", rss_feeds=["https://user:pass@example.com/feed"])
    ok = CreateSeasonRequest(name="Arena", rss_feeds=["https://example.com/feed.xml"])
    assert ok.rss_feeds == ["https://example.com/feed.xml"]


def test_credential_payload_is_typed_per_provider():
    with pytest.raises(ValidationError):
        CredentialUpsertRequest(provider="openrouter", payload={"anything": "x"})
    with pytest.raises(ValidationError):
        CredentialUpsertRequest(
            provider="openrouter", payload={"api_key": "k", "extra": "nope"}
        )
    with pytest.raises(ValidationError):
        CredentialUpsertRequest(
            provider="discord", payload={"webhook_url": "https://evil.example.com/hook"}
        )
    ok = CredentialUpsertRequest(provider="telegram", payload={"bot_token": "t", "chat_id": 42})
    assert ok.payload == {"bot_token": "t", "chat_id": "42"}


# --- T212 catalog + credential deletion --------------------------------------

async def test_catalog_sync_without_t212_credentials_is_403(db_session: AsyncSession):
    user = await _make_user(db_session, "sub-nocred", "nocred@example.com")
    with pytest.raises(HTTPException) as exc:
        await trigger_t212_catalog_sync(force=True, user=user, db=db_session)
    assert exc.value.status_code == 403


async def test_delete_credential(db_session: AsyncSession):
    user = await _make_user(db_session, "sub-cred", "cred@example.com")
    await upsert_credential(
        CredentialUpsertRequest(provider="openrouter", payload={"api_key": "secret-key"}),
        user=user,
        db=db_session,
    )
    res = await delete_credential("openrouter", user=user, db=db_session)
    assert res["status"] == "deleted"
    with pytest.raises(HTTPException) as exc:
        await delete_credential("openrouter", user=user, db=db_session)
    assert exc.value.status_code == 404


async def test_delete_monitor_and_season(seeded_season, db_session: AsyncSession):
    user, season = seeded_season
    mon = Monitor(
        user_id=user.id,
        season_id=season.id,
        t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL",
        condition="price_above",
        threshold=Decimal("210"),
        expires_at=utcnow() + timedelta(days=1),
    )
    db_session.add(mon)
    await db_session.commit()
    assert (await delete_monitor(season.id, mon.id, user=user, db=db_session))["status"] == "deleted"
    assert (await delete_season(season.id, user=user, db=db_session))["status"] == "deleted"
