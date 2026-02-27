"""Request/WebSocket auth compatible with habla-ios Authorization header usage."""

from __future__ import annotations

import hashlib
import hmac
from functools import lru_cache

from fastapi import Header, HTTPException, WebSocket, WebSocketException, status

from app.config import HABLA_APP_BUNDLE_ID, HABLA_SECRET

DEVICE_ID_HEADER = "X-Habla-Device-ID"


def auth_enabled() -> bool:
    return bool(HABLA_SECRET)


def _normalize_authorization_token(authorization: str | None) -> str:
    if not authorization:
        return ""

    token = authorization.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _normalize_device_id(device_id: str | None) -> str:
    return (device_id or "").strip()


@lru_cache(maxsize=1)
def _expected_token() -> str:
    if not auth_enabled():
        return ""

    digest = hmac.new(
        HABLA_SECRET.encode("utf-8"),
        HABLA_APP_BUNDLE_ID.encode("utf-8"),
        hashlib.sha256,
    )
    return digest.hexdigest()


def is_authorized(authorization: str | None) -> bool:
    if not auth_enabled():
        return True

    provided = _normalize_authorization_token(authorization)
    expected = _expected_token()
    return bool(provided) and hmac.compare_digest(provided, expected)


def require_authorized_request(authorization: str | None = Header(default=None)) -> None:
    if is_authorized(authorization):
        return
    raise HTTPException(status_code=401, detail="unauthorized")


def optional_device_id(
    x_habla_device_id: str | None = Header(default=None, alias=DEVICE_ID_HEADER),
) -> str | None:
    normalized = _normalize_device_id(x_habla_device_id)
    return normalized or None


def require_device_id(
    x_habla_device_id: str | None = Header(default=None, alias=DEVICE_ID_HEADER),
) -> str:
    normalized = _normalize_device_id(x_habla_device_id)
    if not normalized:
        raise HTTPException(status_code=400, detail=f"missing {DEVICE_ID_HEADER} header")
    return normalized


def require_authorized_websocket(ws: WebSocket) -> None:
    if is_authorized(ws.headers.get("authorization")):
        return

    raise WebSocketException(
        code=status.WS_1008_POLICY_VIOLATION,
        reason="unauthorized",
    )
