"""ARAC-01.5 regression: QStash publish wire format and failure surfacing.

Root cause (proven with the official SDK, upstash/qstash-py): the publish
destination goes RAW into the request path — `/v2/publish/https://host/path` —
because `destination_path()` returns the URL unencoded. Our previous
`quote(url, safe='')` sent `https%3A%2F%2F...`, which QStash rejects with
HTTP 400 {"error": ...} (the encoded segment no longer starts with a valid
http(s):// protocol). `raise_for_status()` then discarded the error body, so
production logs only said '400 Client Error: Bad Request'.

Evidence sources:
- https://upstash.com/docs/qstash/api-reference/messages/publish-a-message
  (destination spec, headers spec, 400 -> {"error": "<string>"});
- upstash/qstash-py qstash/http.py `destination_path` (raw URL, no encoding).

These tests run against a local FakeQStash (no real credentials, no network
beyond 127.0.0.1) and pin:
  - the exact request line (raw destination — the root-cause regression);
  - required headers (auth, content-type, dedupe id, retries, timeout);
  - 2xx without messageId is NOT treated as an accepted publish;
  - non-2xx failures surface QStash's error body in the raised exception,
    without ever leaking the token.
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.update({
    "SENTRY_DSN": "",
    "ALERT_WEBHOOK_URL": "",
    "DATABASE_URL": "",
    "QSTASH_TOKEN": "test-qstash-token-do-not-leak",
    "QSTASH_URL": "http://127.0.0.1:1",  # overridden per-test via patched_settings
    "PUBLIC_BASE_URL": "https://arac-bot-test.example.com",
})

from config.settings import settings  # noqa: E402

from fake_qstash import FakeQStash  # noqa: E402
from helpers import run_tests  # noqa: E402
from test_serverless_cycle import patched_settings  # noqa: E402  (reuses the settings patcher)

TOKEN = "test-qstash-token-do-not-leak"


def _publish_against(fake: FakeQStash):
    import api.common as common

    with patched_settings(QSTASH_URL=fake.base_url, QSTASH_TOKEN=TOKEN,
                          PUBLIC_BASE_URL="https://arac-bot-test.example.com"):
        return common.enqueue_hourly_cycle()


def test_publish_sends_raw_destination_like_official_sdk():
    """ROOT-CAUSE REGRESSION: the request line must carry the destination URL
    RAW (not percent-encoded) exactly as the official SDK sends it."""
    fake = FakeQStash(status=200, payload={"messageId": "msg_abc"}).start()
    try:
        message_id = _publish_against(fake)
        assert message_id == "msg_abc"
        request_line = fake.last()["request_line"]
        assert request_line == (
            "POST /v2/publish/https://arac-bot-test.example.com/api/worker HTTP/1.1"
        ), f"destination must go RAW in the path, got: {request_line}"
        assert "%3A" not in fake.last()["path"] and "%2F" not in fake.last()["path"]
    finally:
        fake.stop()


def test_publish_sends_documented_headers_and_body():
    fake = FakeQStash(status=200, payload={"messageId": "msg_1"}).start()
    try:
        _publish_against(fake)
        headers = fake.last()["headers"]
        assert headers["authorization"] == f"Bearer {TOKEN}"
        assert headers["content-type"] == "application/json"
        assert headers["upstash-retries"] == "3"           # documented header
        assert headers["upstash-timeout"] == "300s"        # <value><unit> format
        dedupe = headers["upstash-deduplication-id"]
        expected_prefix = f"hourly-analysis-{time.strftime('%Y%m%d%H', time.gmtime())}"
        assert dedupe == expected_prefix, "dedupe id must be hourly and deterministic"
        body = json.loads(fake.last()["body"])
        assert body["source"] == "cron-job.org" and isinstance(body["requested_at"], int)
    finally:
        fake.stop()


def test_dedupe_id_stable_within_the_same_hour():
    fake = FakeQStash(status=200, payload={"messageId": "msg_x"}).start()
    try:
        _publish_against(fake)
        first = fake.last()["headers"]["upstash-deduplication-id"]
        _publish_against(fake)
        second = fake.last()["headers"]["upstash-deduplication-id"]
        assert first == second, "same-hour publishes must share the dedupe id"
    finally:
        fake.stop()


def test_400_body_is_surfaced_and_token_never_leaks():
    """The production incident: QStash answered 400 and the code hid the body.
    The raised error must carry QStash's {"error": ...} message (sanitized)."""
    fake = FakeQStash(status=400, payload={"error": "Invalid destination url"}).start()
    try:
        try:
            _publish_against(fake)
            raise AssertionError("400 publish must raise, never mask as success")
        except RuntimeError as exc:
            message = str(exc)
            assert "Invalid destination url" in message, (
                "QStash's error body must be included in the raised error"
            )
            assert "400" in message
            assert TOKEN not in message, "the token must never leak into errors/logs"
    finally:
        fake.stop()


def test_401_is_surfaced():
    fake = FakeQStash(status=401, payload={"error": "Unauthorized"}).start()
    try:
        try:
            _publish_against(fake)
            raise AssertionError("401 publish must raise")
        except RuntimeError as exc:
            assert "401" in str(exc) and "Unauthorized" in str(exc)
            assert TOKEN not in str(exc)
    finally:
        fake.stop()


def test_2xx_without_message_id_is_not_an_accepted_publish():
    """202 must only be returned after a CONFIRMED enqueue: a 2xx response
    without messageId raises instead of faking success."""
    fake = FakeQStash(status=200, payload={"deduplicated": True}).start()
    try:
        try:
            _publish_against(fake)
            raise AssertionError("2xx without messageId must raise")
        except RuntimeError as exc:
            assert "messageId" in str(exc)
    finally:
        fake.stop()


def test_deduplicated_response_still_returns_message_id():
    fake = FakeQStash(status=200, payload={"messageId": "msg_dup", "deduplicated": True}).start()
    try:
        assert _publish_against(fake) == "msg_dup"
    finally:
        fake.stop()


def test_public_base_url_must_be_clean_origin():
    import api.common as common

    fake = FakeQStash().start()
    try:
        with patched_settings(QSTASH_URL=fake.base_url, QSTASH_TOKEN=TOKEN,
                              PUBLIC_BASE_URL="https://example.com/path?q=1"):
            try:
                common.enqueue_hourly_cycle()
                raise AssertionError("dirty PUBLIC_BASE_URL must be rejected upfront")
            except RuntimeError as exc:
                assert "clean http(s) origin" in str(exc)
    finally:
        fake.stop()


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
