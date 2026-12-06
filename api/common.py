"""Shared security and delivery helpers for Vercel Functions."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import requests
import sentry_sdk
from fastapi import HTTPException, Request

from config.settings import settings


def init_sentry() -> None:
    if not settings.SENTRY_DSN:
        return
    options = {"dsn": settings.SENTRY_DSN, "send_default_pii": False}
    try:
        # `enable_logs` exists only in recent SDK releases; keep the API module
        # importable with any sentry-sdk 2.x/3.x (an older local SDK used to
        # raise TypeError and crash the whole deployment at import time).
        sentry_sdk.init(**options, enable_logs=True)
    except TypeError:
        sentry_sdk.init(**options)


def require_bearer(request: Request, expected_secret: str) -> None:
    received = request.headers.get("authorization", "")
    expected = f"Bearer {expected_secret}"
    if not expected_secret or not hmac.compare_digest(received, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _qstash_error_detail(response) -> str:
    """Sanitized QStash error body for exceptions/logs (ARAC-01.5).

    QStash returns the rejection reason as {"error": "<string>"}; raising
    without it hid the actual cause (the previous production failure only said
    '400 Client Error: Bad Request'). The token is scrubbed defensively.
    """
    text = (response.text or "").strip()[:500]
    token = settings.QSTASH_TOKEN
    if token:
        text = text.replace(token, "***")
    return text or f"HTTP {response.status_code} without body"


def enqueue_hourly_cycle() -> str:
    """Durably enqueue work before responding to cron-job.org."""
    if not settings.QSTASH_TOKEN or not settings.PUBLIC_BASE_URL:
        raise RuntimeError("QSTASH_TOKEN and PUBLIC_BASE_URL must be configured")
    worker_url = f"{settings.PUBLIC_BASE_URL}/api/worker"
    if not worker_url.startswith(("http://", "https://")) or any(c in worker_url for c in "?# "):
        raise RuntimeError(
            f"PUBLIC_BASE_URL must be a clean http(s) origin for QStash, got: {worker_url}"
        )
    # The destination goes RAW in the path, exactly like the official SDK
    # (upstash/qstash-py: destination_path() returns the URL unencoded and the
    # path is f"/v2/publish/{destination}"). Percent-encoding the whole URL
    # (previous behavior) makes QStash reject the publish with HTTP 400 — the
    # encoded segment no longer starts with a valid http(s):// protocol.
    response = requests.post(
        f"{settings.QSTASH_URL}/v2/publish/{worker_url}",
        headers={
            "Authorization": f"Bearer {settings.QSTASH_TOKEN}",
            "Content-Type": "application/json",
            "Upstash-Deduplication-Id": f"hourly-analysis-{time.strftime('%Y%m%d%H', time.gmtime())}",
            "Upstash-Retries": "3",
            "Upstash-Timeout": "300s",
        },
        json={"source": "cron-job.org", "requested_at": int(time.time())},
        timeout=10,
    )
    if not 200 <= response.status_code < 300:
        raise RuntimeError(
            f"QStash rejected the publish (HTTP {response.status_code}): "
            f"{_qstash_error_detail(response)}"
        )
    try:
        message_id = str(response.json()["messageId"])
    except (ValueError, KeyError) as exc:
        # A 2xx without messageId is not an accepted publish: never answer 202
        # for an enqueue QStash did not confirm.
        raise RuntimeError(
            f"QStash returned HTTP {response.status_code} without a messageId: "
            f"{_qstash_error_detail(response)}"
        ) from exc
    return message_id


def _b64url(value: bytes) -> bytes:
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def verify_qstash(request: Request, raw_body: bytes) -> None:
    """Verifies QStash's signed JWT including URL and exact raw body hash."""
    signature = request.headers.get("upstash-signature", "")
    parts = signature.split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Missing QStash signature")
    signing_input = f"{parts[0]}.{parts[1]}".encode()
    valid_signature = any(
        key and hmac.compare_digest(_b64url(hmac.new(key.encode(), signing_input, hashlib.sha256).digest()).decode(), parts[2])
        for key in (settings.QSTASH_CURRENT_SIGNING_KEY, settings.QSTASH_NEXT_SIGNING_KEY)
    )
    if not valid_signature:
        raise HTTPException(status_code=401, detail="Invalid QStash signature")
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="Invalid QStash payload") from exc
    now = time.time()
    expected_url = f"{settings.PUBLIC_BASE_URL}/api/worker"
    if payload.get("iss") != "Upstash" or payload.get("sub") != expected_url or payload.get("exp", 0) < now or payload.get("nbf", now) > now:
        raise HTTPException(status_code=401, detail="Expired or misaddressed QStash message")
    if not hmac.compare_digest(payload.get("body", ""), _b64url(hashlib.sha256(raw_body).digest()).decode()):
        raise HTTPException(status_code=401, detail="QStash body integrity check failed")


def require_authenticated_user(request: Request) -> dict:
    token = request.cookies.get(settings.AUTH_COOKIE_NAME)
    if not token or not settings.SUPABASE_URL or not settings.SUPABASE_ANON_KEY:
        raise HTTPException(status_code=401, detail="Authentication required")
    response = requests.get(
        f"{settings.SUPABASE_URL}/auth/v1/user",
        headers={"Authorization": f"Bearer {token}", "apikey": settings.SUPABASE_ANON_KEY}, timeout=8,
    )
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return response.json()


def require_csrf(request: Request) -> None:
    cookie = request.cookies.get(settings.CSRF_COOKIE_NAME, "")
    header = request.headers.get("x-csrf-token", "")
    if not cookie or not header or not hmac.compare_digest(cookie, header):
        raise HTTPException(status_code=403, detail="CSRF validation failed")
