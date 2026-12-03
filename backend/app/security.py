from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException, Request, Response, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from starlette.responses import JSONResponse

from app.config import settings

SESSION_COOKIE_NAME = "np_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 14  # 14 days
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _get_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="news-planets-session-v1")


def create_session_token() -> str:
    return _get_serializer().dumps({"role": "owner", "ts": int(time.time())})


def verify_session_token(token: str) -> bool:
    if not token:
        return False
    try:
        data = _get_serializer().loads(token, max_age=SESSION_MAX_AGE_SECONDS)
        return isinstance(data, dict) and data.get("role") == "owner"
    except (BadSignature, SignatureExpired):
        return False


def set_session_cookie(response: Response) -> None:
    token = create_session_token()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def is_loopback_peer(request: Request) -> bool:
    peer = request.client.host if request.client else ""
    return peer in LOOPBACK_HOSTS


def get_client_ip(request: Request) -> str:
    if is_loopback_peer(request):
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip:
            return cf_ip.strip()
    return request.client.host if request.client else "unknown"


def is_request_authenticated(request: Request) -> bool:
    if not settings.auth_required:
        return True

    # 1. Cloudflare Access Zero Trust header (only trusted when explicitly enabled & via local tunnel)
    if settings.trust_cloudflare_access and is_loopback_peer(request):
        cf_email = request.headers.get("CF-Access-Authenticated-User-Email", "").strip()
        if cf_email:
            return True

    # 2. Signed HttpOnly session cookie
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if cookie_token and verify_session_token(cookie_token):
        return True

    # 3. Direct access token header for API clients
    header_token = request.headers.get("X-Access-Token", "").strip()
    expected = settings.app_access_token.strip()
    if expected and header_token and hmac.compare_digest(header_token, expected):
        return True

    return False


def require_viewer(request: Request) -> None:
    if not is_request_authenticated(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )


def require_admin(request: Request) -> None:
    admin_key = settings.effective_admin_key
    header_key = request.headers.get("X-Admin-Key", "").strip()

    if admin_key and header_key and hmac.compare_digest(header_key, admin_key):
        return

    # If private mode is enabled and the owner has an authenticated session, allow UI refresh
    if settings.auth_required and is_request_authenticated(request):
        return

    # Pure local development fallback: allow only direct localhost calls (not proxied through Cloudflare)
    if not admin_key and not settings.auth_required:
        if is_loopback_peer(request) and not request.headers.get("CF-Connecting-IP"):
            return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin authorization required",
    )


class RateLimitMiddleware:
    def __init__(self, app, max_requests_per_minute: int = 120) -> None:
        self.app = app
        self.max_requests = max_requests_per_minute
        self.window_seconds = 60.0
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    @staticmethod
    def _extract_client_ip(scope: dict) -> str:
        client = scope.get("client")
        peer = client[0] if client else ""
        if peer in LOOPBACK_HOSTS:
            for name, value in scope.get("headers", []):
                if name.lower() == b"cf-connecting-ip":
                    cf_ip = value.decode("latin-1").strip()
                    if cf_ip:
                        return cf_ip
        return peer or "unknown"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Skip rate limit for static assets, health check, and media streaming
        path = scope.get("path", "")
        if not path.startswith("/api/") or path in ("/api/health", "/api/media/file"):
            await self.app(scope, receive, send)
            return

        ip = self._extract_client_ip(scope)
        now = time.monotonic()
        bucket = self._hits[ip]
        while bucket and now - bucket[0] > self.window_seconds:
            bucket.popleft()

        if len(bucket) >= self.max_requests:
            response = JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={"detail": "Too many requests. Please slow down."},
                headers={"Retry-After": "60"},
            )
            await response(scope, receive, send)
            return

        bucket.append(now)
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    _SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
        (
            b"content-security-policy",
            b"default-src 'self'; "
            b"script-src 'self' 'unsafe-inline'; "
            b"style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            b"font-src 'self' https://fonts.gstatic.com data:; "
            b"img-src 'self' data: blob: https:; "
            b"media-src 'self' https://d8j0ntlcm91z4.cloudfront.net; "
            b"connect-src 'self'; "
            b"frame-ancestors 'none';",
        ),
    )

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                for name, value in self._SECURITY_HEADERS:
                    if name not in existing:
                        headers.append((name, value))
                        existing.add(name)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


ViewerDep = Depends(require_viewer)
AdminDep = Depends(require_admin)
