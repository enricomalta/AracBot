"""Plain-python regression runner: executes each test module in its own
subprocess (isolating config.settings env caching). Requires only the runtime
requirements plus httpx (for the FastAPI TestClient).

Usage (from the repository root):
    python tests/run_all.py
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

MODULES = [
    "test_api_http_contract.py",      # ARAC-01.4: JSON-only API contract (pins env early)
    "test_endpoint_security.py",      # pins env before settings caching (own subprocess)
    "test_qstash_publish.py",         # ARAC-01.5: wire format + failure surfacing
    "test_qstash_receiver_protocol.py",  # ARAC-01.6: receiver protocol (PyJWT oracle)
    "test_deploy_readiness.py",       # ARAC-01.3: manifests/models/Vercel config
    "test_historical_window.py",
    "test_logging_serverless.py",
    "test_market_data_collector.py",
    "test_serverless_cycle.py",
]


def main() -> int:
    failed = []
    for module in MODULES:
        print(f"\n{'=' * 70}\n{module}\n{'=' * 70}")
        proc = subprocess.run([sys.executable, str(HERE / module)], cwd=str(ROOT))
        if proc.returncode != 0:
            failed.append(module)
    print(f"\n{'=' * 70}")
    if failed:
        print("FAILED MODULES:", ", ".join(failed))
        return 1
    print("ALL ARAC-01 REGRESSION MODULES PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
