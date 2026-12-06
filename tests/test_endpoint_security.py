"""ARAC-01 regression: the 14 endpoint security tests from the backend validation
round, preserved verbatim in expectation, plus the DATABASE_URL validation checks.

NOTE ON IMPORT ORDER: this module mutates os.environ BEFORE importing api.server
(config.settings caches env at first import). Under pytest this module is
collected first (alphabetical order); under tests/run_all.py each module runs in
its own subprocess. Keep this file alphabetically first when adding modules.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.update({
    # Tests must never reach real observability/notification services even when
    # a developer .env exists (load_dotenv does not override existing vars).
    "SENTRY_DSN": "",
    "ALERT_WEBHOOK_URL": "",
    "PUBLIC_BASE_URL": "https://aracbot-test.example.com",
    "CRON_TRIGGER_SECRET": "test-cron-secret",
    "QSTASH_TOKEN": "test-qstash-token",
    "QSTASH_CURRENT_SIGNING_KEY": "test-current-key",
    "QSTASH_NEXT_SIGNING_KEY": "test-next-key",
    "QSTASH_URL": "http://127.0.0.1:1",  # port 1 -> instant connection refused
    "DATABASE_URL": "",
})

from fastapi.testclient import TestClient  # noqa: E402

import api.server  # noqa: E402
from config.settings import settings  # noqa: E402

from helpers import make_qstash_signature, run_tests  # noqa: E402

# Derived from the CACHED settings so the forged signatures always match what
# verify_qstash checks — robust to pytest sharing one process between modules
# (config.settings caches whatever PUBLIC_BASE_URL the first module pinned).
SUB = f"{settings.PUBLIC_BASE_URL}/api/worker"
BODY = b'{"source":"cron-job.org"}'


def _client():
    return TestClient(api.server.app, raise_server_exceptions=False)


# ---------------------------------------------------------------- the 14 preserved tests

def test_01_get_cron_health():
    r = _client().get("/api/cron")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_02_post_cron_no_auth_401():
    assert _client().post("/api/cron").status_code == 401


def test_03_post_cron_wrong_secret_401():
    r = _client().post("/api/cron", headers={"Authorization": "Bearer wrong-secret"})
    assert r.status_code == 401


def test_04_post_cron_valid_bearer_unreachable_qstash_500():
    r = _client().post("/api/cron", headers={"Authorization": "Bearer test-cron-secret"})
    assert r.status_code == 500  # config error surfaces loudly, never silently accepted


def test_05_worker_no_signature_401():
    assert _client().post("/api/worker", content=b"{}").status_code == 401


def test_06_worker_garbage_signature_401():
    r = _client().post("/api/worker", content=b"{}", headers={"Upstash-Signature": "a.b.c"})
    assert r.status_code == 401


def test_07_worker_valid_signature_no_database_url_500():
    sig = make_qstash_signature(BODY, "test-current-key", SUB)
    r = _client().post("/api/worker", content=BODY, headers={"Upstash-Signature": sig})
    assert r.status_code == 500  # DB misconfiguration surfaces instead of fake success


def test_08_worker_wrong_sub_url_401():
    sig = make_qstash_signature(BODY, "test-current-key", "https://evil.example.com/api/worker")
    r = _client().post("/api/worker", content=BODY, headers={"Upstash-Signature": sig})
    assert r.status_code == 401


def test_09_worker_tampered_body_401():
    sig = make_qstash_signature(BODY, "test-current-key", SUB)
    r = _client().post("/api/worker", content=b'{"source":"attacker"}',
                       headers={"Upstash-Signature": sig})
    assert r.status_code == 401


def test_10_worker_expired_message_401():
    sig = make_qstash_signature(BODY, "test-current-key", SUB, expired=True)
    r = _client().post("/api/worker", content=BODY, headers={"Upstash-Signature": sig})
    assert r.status_code == 401


def test_11_approve_no_csrf_403():
    assert _client().post("/api/approve-purchase", json={"suggestion_id": 1}).status_code == 403


def test_12_approve_csrf_ok_no_session_401():
    client = _client()
    client.cookies.set("csrf_token", "abc123")
    r = client.post("/api/approve-purchase", json={"suggestion_id": 1},
                    headers={"X-CSRF-Token": "abc123"})
    assert r.status_code == 401


def test_13_approve_csrf_mismatch_403():
    client = _client()
    client.cookies.set("csrf_token", "abc123")
    r = client.post("/api/approve-purchase", json={"suggestion_id": 1},
                    headers={"X-CSRF-Token": "mismatch"})
    assert r.status_code == 403


def test_14_approve_invalid_suggestion_id_422():
    r = _client().post("/api/approve-purchase", json={"suggestion_id": 0})
    assert r.status_code == 422  # pydantic gt=0


# ------------------------------------------------------- DATABASE_URL validation checks

def test_15_db_url_empty_rejected():
    from data.database import SupabaseDatabaseManager
    try:
        SupabaseDatabaseManager(database_url="")
        raise AssertionError("empty DATABASE_URL must raise RuntimeError")
    except RuntimeError as exc:
        assert "DATABASE_URL is required" in str(exc)


def test_16_db_url_bracketed_host_rejected():
    from data.database import SupabaseDatabaseManager
    try:
        SupabaseDatabaseManager(database_url="postgresql://u:p@[fe80::1]/db")
        raise AssertionError("bracketed hostname must raise RuntimeError")
    except RuntimeError as exc:
        assert "colchetes" in str(exc)


def test_17_db_connection_failure_gets_actionable_error():
    from data.database import SupabaseDatabaseManager
    db = SupabaseDatabaseManager(database_url="postgresql://u:p@127.0.0.1:1/db")
    try:
        db.get_connection()
        raise AssertionError("unreachable host must raise RuntimeError")
    except RuntimeError as exc:
        assert "pooler.supabase.com" in str(exc)


def test_18_database_manager_alias():
    from data.database import DatabaseManager, SupabaseDatabaseManager
    assert DatabaseManager is SupabaseDatabaseManager


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
