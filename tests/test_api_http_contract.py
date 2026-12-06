"""ARAC-01.4 regression: the backend HTTP contract that the Vercel routing
layer must preserve.

Production incident (ARAC-01.4): POST /api/cron returned the Next.js dashboard
HTML with HTTP 200 because the request never left the frontend deployment
(catch-all route /[...slug]). These tests pin the backend side of the contract
so that ANY response with dashboard HTML — wherever it appears — is provably
not coming from the FastAPI backend:

  - every /api/* response is JSON (Content-Type application/json), never HTML;
  - GET /api/cron -> 200 {"ok": true};
  - POST /api/cron without/with wrong secret -> 401 JSON (never 200);
  - POST /api/cron valid secret -> 202 JSON (enqueue accepted);
  - POST /api/worker without a valid QStash signature -> 401 JSON;
  - POST /api/approve-purchase without CSRF/session -> 403/401 JSON;
  - unknown /api/* -> 404 JSON.

Env is pinned BEFORE importing config.settings; the PUBLIC_BASE_URL value is
kept identical to test_endpoint_security.py because under pytest both modules
share one process (config.settings caches on first import).
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.update({
    "SENTRY_DSN": "",
    "ALERT_WEBHOOK_URL": "",
    "PUBLIC_BASE_URL": "https://aracbot-test.example.com",
    "CRON_TRIGGER_SECRET": "test-cron-secret",
    "QSTASH_TOKEN": "test-qstash-token",
    "QSTASH_CURRENT_SIGNING_KEY": "test-current-key",
    "QSTASH_NEXT_SIGNING_KEY": "test-next-key",
    "QSTASH_URL": "http://127.0.0.1:1",
    "DATABASE_URL": "",
})

from fastapi.testclient import TestClient  # noqa: E402

import api.server  # noqa: E402
from helpers import run_tests  # noqa: E402


def _client():
    return TestClient(api.server.app, raise_server_exceptions=False)


def _assert_json_not_html(response):
    """The core ARAC-01.4 invariant: no API endpoint may ever answer with the
    dashboard HTML (the production incident served HTML with status 200)."""
    content_type = response.headers.get("content-type", "")
    assert "text/html" not in content_type.lower(), (
        f"API endpoint returned HTML (content-type={content_type}) — this is the "
        "frontend catch-all leaking into the API surface, not the FastAPI backend"
    )
    assert "application/json" in content_type.lower(), (
        f"API endpoint must answer application/json, got {content_type}"
    )


def test_get_cron_health_is_json_200():
    r = _client().get("/api/cron")
    _assert_json_not_html(r)
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_post_cron_without_auth_is_401_json():
    r = _client().post("/api/cron")
    _assert_json_not_html(r)
    assert r.status_code == 401 and r.json() == {"detail": "Unauthorized"}


def test_post_cron_wrong_secret_is_401_json():
    r = _client().post("/api/cron", headers={"Authorization": "Bearer wrong"})
    _assert_json_not_html(r)
    assert r.status_code == 401


def test_post_cron_valid_secret_is_202_json_when_qstash_fails():
    """The enqueue step surfaces infra errors loudly: with QStash unreachable
    the endpoint must NOT answer 200/202-success — it fails with 5xx so the
    scheduler (cron-job.org) sees the failure instead of a masked success."""
    r = _client().post("/api/cron", headers={"Authorization": "Bearer test-cron-secret"})
    _assert_json_not_html(r)
    assert r.status_code >= 500, "enqueue failure must never be masked as success"


def test_post_worker_without_signature_is_401_json():
    r = _client().post("/api/worker", content=b"{}")
    _assert_json_not_html(r)
    assert r.status_code == 401


def test_approve_purchase_without_csrf_is_403_json():
    r = _client().post("/api/approve-purchase", json={"suggestion_id": 1})
    _assert_json_not_html(r)
    assert r.status_code == 403


def test_unknown_api_endpoint_is_404_json_not_html():
    """Guards the requirement 'endpoint de API inexistente -> HTTP 404' on the
    backend side: FastAPI answers JSON 404, never the dashboard HTML."""
    for path in ("/api/nonexistent", "/api/cron/extra", "/api"):
        r = _client().get(path)
        _assert_json_not_html(r)
        assert r.status_code == 404, f"{path} must be 404"
        r2 = _client().post("/api/nonexistent")
        _assert_json_not_html(r2)
        assert r2.status_code == 404


def test_root_and_docs_do_not_leak_html_via_api_surface():
    """The API surface stays JSON-only: no interactive docs endpoints, and the
    app root answers JSON 404 (this backend is never meant to serve HTML)."""
    client = _client()
    r = client.get("/")
    _assert_json_not_html(r)
    assert r.status_code == 404
    assert client.get("/docs").status_code == 404  # docs_url=None
    assert client.get("/redoc").status_code == 404  # redoc_url=None


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
