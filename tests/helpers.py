"""Shared helpers for the ARAC-01 regression suite (no external test framework)."""
import base64
import hashlib
import hmac
import json
import time


def b64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def make_qstash_signature(body: bytes, key: str, sub: str, expired: bool = False) -> str:
    """Forge a QStash-style JWT the same way api.common.verify_qstash expects."""
    now = int(time.time())
    payload = {
        "iss": "Upstash",
        "sub": sub,
        "exp": now - 100 if expired else now + 600,
        "nbf": now - 200 if expired else now - 10,
        "body": b64url(hashlib.sha256(body).digest()).decode(),
    }
    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode()
    claims = b64url(json.dumps(payload).encode()).decode()
    signing_input = f"{header}.{claims}".encode()
    signature = b64url(hmac.new(key.encode(), signing_input, hashlib.sha256).digest()).decode()
    return f"{header}.{claims}.{signature}"


def run_tests(globals_dict) -> int:
    """Plain-python runner so every module works without pytest installed."""
    import sys
    tests = [(name, fn) for name, fn in sorted(globals_dict.items())
             if name.startswith("test_") and callable(fn)]
    failed = []
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed.append(name)
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - len(failed)}/{len(tests)} tests passed in this module")
    if failed:
        print("Failed:", ", ".join(failed))
    return 1 if failed else 0
