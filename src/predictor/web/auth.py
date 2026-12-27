"""Constant-time token authentication for private API & UI."""

from __future__ import annotations

import hmac
from fastapi import HTTPException, Request, status

from ..config import get_access_token

SESSION_COOKIE_NAME = "predictor_token"


def verify_token_value(candidate: str | None) -> bool:
    expected = get_access_token()
    if not expected:
        return False
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip().encode("utf-8"), expected.strip().encode("utf-8"))


def require_auth(request: Request) -> str:
    """Validate Authorization: Bearer <token> or HTTP-only session cookie."""
    expected = get_access_token()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="APP_ACCESS_TOKEN is not configured on the server",
        )
    auth_hdr = request.headers.get("Authorization", "")
    token: str | None = None
    if auth_hdr.lower().startswith("bearer "):
        token = auth_hdr[7:].strip()
    if not token:
        token = request.cookies.get(SESSION_COOKIE_NAME)
    if not verify_token_value(token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing access token",
        )
    return "operator"
