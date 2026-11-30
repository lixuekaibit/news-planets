from __future__ import annotations

import hmac

from fastapi import APIRouter, HTTPException, Request, Response, status

from app.config import settings
from app.schemas import AuthStatusOut, LoginRequest
from app.security import (
    clear_session_cookie,
    is_request_authenticated,
    set_session_cookie,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/status", response_model=AuthStatusOut)
def auth_status(request: Request) -> AuthStatusOut:
    mode = "none"
    if settings.trust_cloudflare_access and settings.app_access_token.strip():
        mode = "cloudflare_or_passcode"
    elif settings.trust_cloudflare_access:
        mode = "cloudflare_access"
    elif settings.app_access_token.strip():
        mode = "passcode"

    return AuthStatusOut(
        auth_required=settings.auth_required,
        authenticated=is_request_authenticated(request),
        auth_mode=mode,
    )


@router.post("/login", response_model=AuthStatusOut)
def login(payload: LoginRequest, response: Response) -> AuthStatusOut:
    expected = settings.app_access_token.strip()
    if not expected:
        return AuthStatusOut(auth_required=False, authenticated=True, auth_mode="none")

    if not hmac.compare_digest(payload.passcode.strip(), expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="访问口令错误",
        )

    set_session_cookie(response)
    return AuthStatusOut(auth_required=True, authenticated=True, auth_mode="passcode")


@router.post("/logout")
def logout(response: Response) -> dict[str, str]:
    clear_session_cookie(response)
    return {"status": "ok"}
