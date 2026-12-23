from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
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


async def _get_or_create_user(
    db: AsyncSession, oidc_sub: str, email: str, display_name: str
) -> User:
    res = await db.execute(select(User).where(User.oidc_sub == oidc_sub))
    user = res.scalar_one_or_none()
    if user is None:
        user = User(oidc_sub=oidc_sub, email=email, display_name=display_name or email)
        db.add(user)
        await db.flush()
        # Ensure default QuotaPolicy exists for every new user
        db.add(QuotaPolicy(user_id=user.id))
        await db.commit()
        await db.refresh(user)
    return user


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
        )

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")


@router.get("/login")
async def login(response: Response):
    settings = get_settings()
    if settings.dev_auth_bypass and settings.app_env in ("development", "test") and settings.t212_env != "live":
        return RedirectResponse(url=settings.frontend_url)

    if not settings.oidc_issuer_url or not settings.oidc_client_id:
        raise HTTPException(status_code=503, detail="Authentik OIDC is not configured")

    meta = await _fetch_oidc_metadata(settings.oidc_issuer_url)
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()

    auth_url = (
        f"{meta['authorization_endpoint']}"
        f"?response_type=code"
        f"&client_id={settings.oidc_client_id}"
        f"&redirect_uri={settings.oidc_redirect_uri}"
        f"&scope=openid%20profile%20email"
        f"&state={state}"
        f"&code_challenge={challenge}"
        f"&code_challenge_method=S256"
    )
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
    code: str,
    state: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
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

    user = await _get_or_create_user(
        db=db,
        oidc_sub=str(info["sub"]),
        email=str(info.get("email") or f"{info['sub']}@oidc.local"),
        display_name=str(info.get("name") or info.get("preferred_username") or ""),
    )

    redirect = RedirectResponse(url=settings.frontend_url, status_code=302)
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
    }
