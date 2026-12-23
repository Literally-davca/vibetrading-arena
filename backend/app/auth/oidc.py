from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import QuotaPolicy, User
from app.db.session import get_db

router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_COOKIE = "vta_session"
OIDC_STATE_COOKIE = "vta_oidc_state"
SESSION_MAX_AGE = 60 * 60 * 24 * 7  # 7 days


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().app_secret, salt="vta-auth-v1")


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def _fetch_oidc_metadata(issuer_url: str) -> dict[str, Any]:
    well_known = issuer_url.rstrip("/") + "/.well-known/openid-configuration"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(well_known)
        resp.raise_for_status()
        return resp.json()


def _email_verified_claim(value: Any) -> bool:
    """IdPs send email_verified as bool, but some send the string "true"."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


async def _get_or_create_user(
    db: AsyncSession,
    oidc_sub: str,
    email: str,
    display_name: str,
    email_verified: bool = False,
) -> User:
    """Resolve an OIDC identity to a local account.

    Pairing an incoming identity with an existing account by e-mail (i.e.
    replacing its oidc_sub) is only allowed when the IdP asserts
    email_verified — otherwise anyone able to register an unverified
    address at the IdP could take over the matching local account.
    A sub/e-mail conflict (sub of account A, e-mail of account B) is a
    409, never a 500 from the unique constraints.
    """
    by_sub = (
        await db.execute(select(User).where(User.oidc_sub == oidc_sub))
    ).scalar_one_or_none()
    by_email = (
        await db.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()

    if by_sub is not None and by_email is not None and by_sub.id != by_email.id:
        raise HTTPException(
            status_code=409,
            detail="OIDC subject and e-mail belong to different accounts",
        )

    try:
        if by_sub is not None:
            # Same identity; only follow an e-mail change the IdP verified
            # (and which no other account owns — checked above).
            if email_verified and by_sub.email != email:
                by_sub.email = email
                await db.commit()
                await db.refresh(by_sub)
            return by_sub

        if by_email is not None:
            if not email_verified:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "An account with this e-mail already exists, but the "
                        "identity provider did not verify the e-mail address"
                    ),
                )
            by_email.oidc_sub = oidc_sub
            await db.commit()
            await db.refresh(by_email)
            return by_email

        user = User(oidc_sub=oidc_sub, email=email, display_name=display_name or email)
        db.add(user)
        await db.flush()
        # Ensure default QuotaPolicy exists for every new user
        db.add(QuotaPolicy(user_id=user.id))
        await db.commit()
        await db.refresh(user)
        return user
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="OIDC subject or e-mail already belongs to another account"
        ) from exc


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    settings = get_settings()
    raw_cookie = request.cookies.get(SESSION_COOKIE)
    if raw_cookie:
        try:
            data = _serializer().loads(raw_cookie, max_age=SESSION_MAX_AGE)
            user_id = data.get("user_id")
            if user_id:
                res = await db.execute(select(User).where(User.id == user_id))
                user = res.scalar_one_or_none()
                if user is not None:
                    return user
        except BadSignature:
            pass

    if settings.dev_auth_bypass and settings.app_env in ("development", "test") and settings.t212_env != "live":
        return await _get_or_create_user(
            db=db,
            oidc_sub="dev-local-user",
            email="dev@vibetrading.local",
            display_name="Dev Trader",
            email_verified=True,
        )

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")


@router.get("/login")
async def login(response: Response):
    settings = get_settings()
    if settings.dev_auth_bypass and settings.app_env in ("development", "test") and settings.t212_env != "live":
        return RedirectResponse(url=settings.frontend_url)

    if not settings.oidc_issuer_url or not settings.oidc_client_id:
        raise HTTPException(status_code=503, detail="Authentik OIDC is not configured")

    try:
        meta = await _fetch_oidc_metadata(settings.oidc_issuer_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch Authentik OIDC discovery metadata: {exc}") from exc

    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()

    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.oidc_client_id,
            "redirect_uri": settings.oidc_redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    auth_url = f"{meta['authorization_endpoint']}?{query}"
    redirect = RedirectResponse(url=auth_url, status_code=302)
    signed_state = _serializer().dumps({"state": state, "verifier": verifier})
    redirect.set_cookie(
        OIDC_STATE_COOKIE,
        signed_state,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        max_age=600,
    )
    return redirect


@router.get("/callback")
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    if error:
        raise HTTPException(status_code=400, detail=f"OIDC provider returned error: {error}")
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state parameter")

    settings = get_settings()
    raw_state = request.cookies.get(OIDC_STATE_COOKIE)
    if not raw_state:
        raise HTTPException(status_code=400, detail="Missing OIDC state cookie")
    try:
        saved = _serializer().loads(raw_state, max_age=600)
    except BadSignature as exc:
        raise HTTPException(status_code=400, detail="Invalid OIDC state") from exc

    if saved.get("state") != state:
        raise HTTPException(status_code=400, detail="OIDC state mismatch")

    try:
        meta = await _fetch_oidc_metadata(settings.oidc_issuer_url)
        async with httpx.AsyncClient(timeout=15.0) as client:
            token_resp = await client.post(
                meta["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": settings.oidc_redirect_uri,
                    "client_id": settings.oidc_client_id,
                    "client_secret": settings.oidc_client_secret,
                    "code_verifier": saved["verifier"],
                },
            )
            token_resp.raise_for_status()
            tokens = token_resp.json()

            userinfo_resp = await client.get(
                meta["userinfo_endpoint"],
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            userinfo_resp.raise_for_status()
            info = userinfo_resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"OIDC token/userinfo exchange failed: {exc}") from exc

    email_verified = _email_verified_claim(info.get("email_verified"))
    claimed_email = str(info.get("email") or "")
    # An unverified e-mail claim is not trusted at all: it must neither pair
    # with an existing account nor squat that address for a new one.
    email = claimed_email if (claimed_email and email_verified) else f"{info['sub']}@oidc.local"
    user = await _get_or_create_user(
        db=db,
        oidc_sub=str(info["sub"]),
        email=email,
        display_name=str(info.get("name") or info.get("preferred_username") or ""),
        email_verified=email_verified,
    )

    redirect_target = settings.frontend_url.rstrip("/") or "/"
    redirect = RedirectResponse(url=redirect_target, status_code=302)
    session_token = _serializer().dumps({"user_id": user.id})
    redirect.set_cookie(
        SESSION_COOKIE,
        session_token,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        max_age=SESSION_MAX_AGE,
    )
    redirect.delete_cookie(OIDC_STATE_COOKIE)
    return redirect


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "ok"}


@router.get("/me")
async def me(user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "is_admin": bool(user.is_admin),
    }
