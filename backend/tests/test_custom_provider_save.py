"""Saving a custom provider must never be an unnamed HTTP 500.

David added Inferway and got ``HTTP 500 Internal Server Error`` on
save. The save path committed the new provider and *then* rebuilt all
provider summaries — decrypting every stored credential and probing
agy — so one unrelated unreadable record (or the probe) turned a
successful save into a 500, and a retry would duplicate the provider.
Czech decimal commas in the price fields were a plain 422 with raw
JSON in the UI. These tests pin the whole class.
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api import routes
from app.api.routes import (
    CustomProviderRequest,
    _provider_summaries,
    create_custom_provider,
    update_custom_provider,
    upsert_credential,
    CredentialUpsertRequest,
)
from app.db.crypto import decrypt_secret_dict, encrypt_secret_dict
from app.db.models import EncryptedCredential

@pytest.fixture
def seeded_user(seeded_season):
    return seeded_season[0]


INFERWAY = {
    "label": "Inferway",
    "base_url": "https://api.inferway.ai/v1",
    "api_key": "sk-test",
    "model": "qwen/qwen4-35b-a3b-uncensored",
}


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("0,048", Decimal("0.048")),
        ("0.048", Decimal("0.048")),
        ("1 000,50", Decimal("1000.50")),
        ("1.000,50", Decimal("1000.50")),
        (" 0,288 ", Decimal("0.288")),
        ("", None),
        (None, None),
        (0, Decimal("0")),
    ],
)
def test_price_accepts_czech_decimal_comma(raw, expected):
    req = CustomProviderRequest(
        **INFERWAY, price_input_per_1m_usd=raw, price_output_per_1m_usd=raw
    )
    assert req.price_input_per_1m_usd == expected
    assert req.price_output_per_1m_usd == expected


@pytest.mark.parametrize(
    "patch",
    [
        {"label": ["Inferway"]},
        {"label": {"name": "Inferway"}},
        {"label": "Inferway\x00"},
        {"api_key": "sk-\x00test"},
        {"api_key": "sk-test\nsecond-line"},
        {"api_key": "sk test"},
        {"model": "qwen model"},
        {"model": ["qwen"]},
        {"base_url": ["https://api.inferway.ai/v1"]},
    ],
)
def test_provider_text_rejects_garbage_as_form_error(patch):
    with pytest.raises(ValidationError):
        CustomProviderRequest(**{**INFERWAY, **patch})


@pytest.mark.asyncio
async def test_create_custom_provider_with_comma_prices(db_session, seeded_user):
    req = CustomProviderRequest(
        **INFERWAY,
        price_input_per_1m_usd="0,048",
        price_output_per_1m_usd="0,288",
    )
    created = await create_custom_provider(req, user=seeded_user, db=db_session)
    assert created["label"] == "Inferway"
    assert created["price_input_per_1m_usd"] == "0.048"
    assert created["price_output_per_1m_usd"] == "0.288"
    assert created["error"] == ""
    cred = (
        await db_session.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.provider == created["id"]
            )
        )
    ).scalar_one()
    payload = decrypt_secret_dict(cred.encrypted_payload)
    assert payload["api_key"] == "sk-test"
    assert payload["price_input_per_1m_usd"] == "0.048"


@pytest.mark.asyncio
async def test_create_survives_unrelated_unreadable_credential(
    db_session, seeded_user, monkeypatch
):
    """The reported 500 shape: another stored record no longer decrypts.

    Saving must succeed (and not probe agy), summaries must load with
    the broken card named, and the new provider must be present.
    """
    db_session.add(
        EncryptedCredential(
            user_id=seeded_user.id,
            provider="openrouter",
            encrypted_payload="not-a-fernet-token",
        )
    )
    await db_session.commit()

    async def _agy_must_not_run(user_id):  # pragma: no cover - guard
        raise AssertionError("save must not probe agy usage")

    monkeypatch.setattr(routes, "get_agy_usage", _agy_must_not_run)
    created = await create_custom_provider(
        CustomProviderRequest(**INFERWAY), user=seeded_user, db=db_session
    )
    assert created["label"] == "Inferway"

    monkeypatch.undo()

    async def _agy_down(user_id):
        raise RuntimeError("agy unavailable")

    monkeypatch.setattr(routes, "get_agy_usage", _agy_down)
    summaries = await _provider_summaries(db_session, seeded_user)
    by_id = {p["id"]: p for p in summaries}
    assert by_id[created["id"]]["label"] == "Inferway"
    assert "dešifrovat" in by_id["openrouter"]["error"]
    assert by_id["openrouter"]["configured"] is True


@pytest.mark.asyncio
async def test_update_unreadable_custom_provider(db_session, seeded_user):
    cred = EncryptedCredential(
        user_id=seeded_user.id,
        provider="custom-deadbeef",
        encrypted_payload="not-a-fernet-token",
    )
    db_session.add(cred)
    await db_session.commit()

    # Empty key = keep stored one, but it cannot be read: named 409.
    with pytest.raises(HTTPException) as excinfo:
        await update_custom_provider(
            "custom-deadbeef",
            CustomProviderRequest(**{**INFERWAY, "api_key": ""}),
            user=seeded_user,
            db=db_session,
        )
    assert excinfo.value.status_code == 409
    assert "dešifrovat" in excinfo.value.detail

    # Entering a fresh key overwrites the broken record (self-healing).
    updated = await update_custom_provider(
        "custom-deadbeef",
        CustomProviderRequest(**INFERWAY),
        user=seeded_user,
        db=db_session,
    )
    assert updated["label"] == "Inferway"
    await db_session.refresh(cred)
    assert decrypt_secret_dict(cred.encrypted_payload)["api_key"] == "sk-test"


@pytest.mark.asyncio
async def test_update_keeps_stored_key_and_prices(db_session, seeded_user):
    created = await create_custom_provider(
        CustomProviderRequest(**INFERWAY), user=seeded_user, db=db_session
    )
    updated = await update_custom_provider(
        created["id"],
        CustomProviderRequest(
            **{**INFERWAY, "api_key": "", "model": "other/model"},
            price_input_per_1m_usd="0,5",
        ),
        user=seeded_user,
        db=db_session,
    )
    assert updated["model"] == "other/model"
    assert updated["price_input_per_1m_usd"] == "0.5"
    cred = (
        await db_session.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.provider == created["id"]
            )
        )
    ).scalar_one()
    assert decrypt_secret_dict(cred.encrypted_payload)["api_key"] == "sk-test"


@pytest.mark.asyncio
async def test_upsert_model_only_edit_with_unreadable_record(
    db_session, seeded_user
):
    db_session.add(
        EncryptedCredential(
            user_id=seeded_user.id,
            provider="groq",
            encrypted_payload="not-a-fernet-token",
        )
    )
    await db_session.commit()
    req = CredentialUpsertRequest(
        provider="groq", payload={"api_key": "", "model": "llama-3.3-70b"}
    )
    with pytest.raises(HTTPException) as excinfo:
        await upsert_credential(req, user=seeded_user, db=db_session)
    assert excinfo.value.status_code == 409
    # With a fresh key the same save overwrites and succeeds.
    req = CredentialUpsertRequest(
        provider="groq", payload={"api_key": "gsk-new", "model": "llama-3.3-70b"}
    )
    assert await upsert_credential(req, user=seeded_user, db=db_session) == {
        "status": "saved",
        "provider": "groq",
    }


@pytest.mark.asyncio
async def test_commit_conflict_is_named_not_500(seeded_user):
    class _Result:
        def scalars(self):
            return self

        def all(self):
            return []

    class _Db:
        rolled_back = False

        async def execute(self, stmt):
            return _Result()

        def add(self, obj):
            pass

        async def commit(self):
            raise IntegrityError("insert", {}, Exception("unique"))

        async def rollback(self):
            self.rolled_back = True

    db = _Db()
    with pytest.raises(HTTPException) as excinfo:
        await create_custom_provider(
            CustomProviderRequest(**INFERWAY), user=seeded_user, db=db
        )
    assert excinfo.value.status_code == 409
    assert db.rolled_back is True


@pytest.mark.asyncio
async def test_summaries_tolerate_non_dict_payload(db_session, seeded_user, monkeypatch):
    db_session.add(
        EncryptedCredential(
            user_id=seeded_user.id,
            provider="custom-cafef00d",
            encrypted_payload=encrypt_secret_dict({"label": "x"}),
        )
    )
    # A payload that decrypts but is not an object (legacy/corrupt).
    from cryptography.fernet import Fernet

    from app.config import get_settings

    token = Fernet(get_settings().encryption_key.encode("ascii")).encrypt(b'"just-a-string"').decode()
    db_session.add(
        EncryptedCredential(
            user_id=seeded_user.id,
            provider="custom-12345678",
            encrypted_payload=token,
        )
    )
    await db_session.commit()

    async def _agy_down(user_id):
        raise RuntimeError("agy unavailable")

    monkeypatch.setattr(routes, "get_agy_usage", _agy_down)
    summaries = await _provider_summaries(db_session, seeded_user)
    by_id = {p["id"]: p for p in summaries}
    assert "dešifrovat" in by_id["custom-12345678"]["error"]
    assert by_id["custom-cafef00d"]["label"] == "x"


@pytest.mark.asyncio
async def test_first_save_without_key_is_named_422(db_session, seeded_user):
    req = CredentialUpsertRequest(
        provider="groq", payload={"api_key": "", "model": "llama-3.3-70b"}
    )
    with pytest.raises(HTTPException) as excinfo:
        await upsert_credential(req, user=seeded_user, db=db_session)
    assert excinfo.value.status_code == 422
    assert "nesmí být prázdný" in excinfo.value.detail
