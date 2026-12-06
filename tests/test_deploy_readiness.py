"""ARAC-01.3 regression: deployment/dependency readiness for the Vercel build.

Root cause locked in ARAC-01.3: since Oct/2025 Vercel installs Python
dependencies with uv and a pyproject.toml takes precedence over
requirements.txt (vercel/vercel#14041). Our pyproject.toml had a [project]
table WITHOUT dependencies, so the production build installed nothing and
api/server.py crashed at its first third-party import (sentry_sdk, line 4)
on every invocation.

These tests keep every deployment manifest honest:
  - pyproject.toml must declare the runtime dependencies;
  - requirements.txt (local/pip source) must stay in parity with pyproject;
  - every third-party import of the runtime chain must be declared;
  - dev-only dependencies stay out of the runtime manifests;
  - the Vercel function config and model artifacts must be consistent.

No environment mutation happens here (no config import), so this module is
safe under any pytest collection order.
"""
import importlib.util
import json
import re
import sys
import tomllib
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import run_tests  # noqa: E402

# Every third-party module imported by the SERVERLESS runtime chain
# (api/server.py -> main.py -> data/ml/patterns/news/risk/utils). Values are
# the distribution names as declared in the manifests.
RUNTIME_IMPORTS = {
    "sentry_sdk": "sentry-sdk",
    "fastapi": "fastapi",
    "pydantic": "pydantic",  # direct import in api/server.py
    "requests": "requests",
    "pandas": "pandas",
    "numpy": "numpy",
    "talib": "ta-lib",
    "sklearn": "scikit-learn",
    "joblib": "joblib",
    "dotenv": "python-dotenv",
    "feedparser": "feedparser",
    "psycopg": "psycopg",
    "scipy": "scipy",
}

# Local-only dependencies: used by the `--mode report` CLI
# (analysis/performance.py) which never runs on Vercel. Deliberately absent
# from pyproject.toml (their cluster, incl. fontTools/Pillow, costs ~110 MB of
# the 500 MB function bundle limit) but required in requirements.txt.
LOCAL_ONLY_IMPORTS = {
    "matplotlib": "matplotlib",
    "seaborn": "seaborn",
}

# Files that ARE part of the serverless bundle (excluded dirs never ship).
SERVERLESS_CHAIN_FILES = [
    "main.py",
    "api/server.py",
    "api/common.py",
    "config/settings.py",
    "data/api_client.py",
    "data/database.py",
    "data/market_data_collector.py",
    "ml/validator.py",
    "ml/feature_engineering.py",
    "ml/prediction_tracker.py",
    "patterns/__init__.py",
    "news/news_sentiment_manager.py",
    "risk/risk_manager.py",
    "utils/helpers.py",
]


def _normalize(name: str) -> str:
    """PEP 503 distribution name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_requirements() -> set:
    deps = set()
    for raw in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # strip environment markers/extras for the name comparison
        name = re.split(r"[<>=!~\[;]", line, maxsplit=1)[0].strip()
        deps.add(_normalize(name))
    return deps


def _parse_pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _pyproject_dependencies() -> set:
    project = _parse_pyproject()["project"]
    return {_normalize(re.split(r"[<>=!~\[;]", dep, maxsplit=1)[0].strip())
            for dep in project.get("dependencies", [])}


def _parse_vercel_json() -> dict:
    return json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- manifest integrity

def test_pyproject_declares_runtime_dependencies():
    """THE ARAC-01.3 regression: a pyproject.toml with a [project] table but no
    dependencies makes Vercel install NOTHING (uv prefers pyproject over
    requirements.txt) and the function crashes at import time in production."""
    project = _parse_pyproject()["project"]
    deps = project.get("dependencies")
    assert isinstance(deps, list) and len(deps) >= 10, (
        "pyproject.toml [project] must declare the runtime dependencies; "
        "Vercel installs from it instead of requirements.txt"
    )
    assert "fastapi" in " ".join(deps) and "sentry-sdk" in " ".join(deps)


def test_requirements_superset_with_documented_local_only_divergence():
    """Vercel installs from pyproject.toml (runtime inference deps); local
    machines install requirements.txt, which additionally carries the
    report-CLI deps. Drift in any other direction must fail."""
    reqs = _parse_requirements()
    proj = _pyproject_dependencies()
    missing_from_requirements = proj - reqs
    assert not missing_from_requirements, (
        f"declared in pyproject but missing from requirements.txt: {sorted(missing_from_requirements)}"
    )
    local_only = reqs - proj
    assert local_only == set(_normalize(d) for d in LOCAL_ONLY_IMPORTS.values()), (
        "requirements.txt − pyproject.toml must be exactly the documented "
        f"local-only set {sorted(LOCAL_ONLY_IMPORTS.values())}; got {sorted(local_only)}"
    )


def test_sentry_sdk_pinned_below_v3():
    """sentry-sdk 3.x dropped the [fastapi] extra entirely; the production pin
    must stay on the 2.x line (>=2.19.2,<3.0.0)."""
    project = _parse_pyproject()["project"]
    sentry_specs = [d for d in project["dependencies"] if d.lower().startswith("sentry-sdk")]
    assert sentry_specs, "sentry-sdk must be declared"
    spec = sentry_specs[0]
    assert "[fastapi]" in spec, "FastAPI integration extra must be kept"
    assert "<3" in spec.replace(" ", ""), "sentry-sdk must be pinned below 3.0.0"
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    req_line = [l for l in requirements.splitlines() if l.strip().startswith("sentry-sdk")][0]
    assert "<3" in req_line.replace(" ", "")


def test_python_runtime_pinned_to_312():
    version_file = ROOT / ".python-version"
    assert version_file.exists(), ".python-version pins the Vercel runtime"
    assert version_file.read_text().strip().startswith("3.12")
    requires = _parse_pyproject()["project"]["requires-python"]
    assert "3.12" in requires, "requires-python must include 3.12"


def test_dev_dependencies_stay_out_of_runtime_manifests():
    """Dev-only tools (pytest/httpx) must never land in the runtime manifests —
    Vercel ships everything reachable, so a dev dep in requirements.txt or
    pyproject.toml bloats the function bundle for no benefit."""
    runtime_manifests = " ".join(_parse_pyproject()["project"]["dependencies"]) + " " + (
        ROOT / "requirements.txt").read_text(encoding="utf-8")
    for dev_dist in ("pytest", "httpx", "uv", "pyjwt"):
        assert not re.search(rf"^\s*{dev_dist}[\s<>=!~]", runtime_manifests, re.MULTILINE), (
            f"dev dependency {dev_dist} leaked into a runtime manifest"
        )


def test_every_serverless_import_is_importable_and_declared_everywhere():
    for module, dist in RUNTIME_IMPORTS.items():
        assert importlib.util.find_spec(module) is not None, (
            f"{module} is not installed in this environment — the test suite "
            "must run with the full runtime requirements"
        )
        assert dist in _parse_requirements(), f"{module} ({dist}) missing from requirements.txt"
        assert dist in _pyproject_dependencies(), f"{module} ({dist}) missing from pyproject.toml"


def test_local_only_deps_declared_locally_and_absent_from_prod():
    for module, dist in LOCAL_ONLY_IMPORTS.items():
        assert importlib.util.find_spec(module) is not None, (
            f"{module} not installed locally — local runs need requirements.txt"
        )
        assert dist in _parse_requirements(), f"{module} ({dist}) missing from requirements.txt"
        assert dist not in _pyproject_dependencies(), (
            f"{module} ({dist}) must stay OUT of pyproject.toml: it is not used "
            "by the serverless chain and would bloat the function bundle"
        )


def test_serverless_chain_never_imports_local_only_deps():
    """Structural guard for the prod bundle: no serverless-reachable module may
    import matplotlib/seaborn (they are excluded from the pyproject manifest)."""
    pattern = re.compile(r"^\s*(import|from)\s+(matplotlib|seaborn)", re.MULTILINE)
    for rel in SERVERLESS_CHAIN_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert not pattern.search(text), f"{rel} imports a local-only dependency"
    # the only sanctioned import site is the local report CLI
    assert pattern.search((ROOT / "analysis" / "performance.py").read_text(encoding="utf-8"))


# ------------------------------------------------------------ Vercel function config

def test_vercel_json_function_config_consistent():
    config = _parse_vercel_json()
    functions = config.get("functions", {})
    assert "api/server.py" in functions, "the FastAPI entrypoint must be configured"
    assert (ROOT / "api" / "server.py").is_file()
    settings_ = functions["api/server.py"]
    duration = settings_.get("maxDuration")
    assert isinstance(duration, int) and 0 < duration <= 800, (
        "maxDuration must stay within Vercel's limits (300s Hobby / 800s Pro)"
    )


def test_include_files_exist_at_repo_root():
    include = _parse_vercel_json()["functions"]["api/server.py"].get("includeFiles", "")
    for name in re.findall(r"[a-zA-Z0-9_.-]+\.pkl", include):
        assert (ROOT / name).is_file(), f"includeFiles references missing artifact: {name}"


def test_ml_artifacts_loadable_for_inference():
    """The deployed models must load with the current library stack (this is
    the inference-side half of the train/inference compatibility audit)."""
    import joblib

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=UserWarning)
        models = joblib.load(ROOT / "ml_models.pkl")
        joblib.load(ROOT / "ml_scalers.pkl")
    assert isinstance(models, dict) and models, "model bundle must contain models"
    assert {"reversal", "continuation"} <= set(models), (
        "expected the reversal/continuation pattern models in the bundle"
    )


def test_excluded_paths_are_not_runtime_imported():
    """Anything excluded from the function bundle must not be imported by the
    runtime chain (guards the excludeFiles list in vercel.json)."""
    excluded_names = {"bitcoin_patterns.db", "tests", "docs", "scripts"}
    api_init = (ROOT / "api" / "__init__.py").read_text(encoding="utf-8") if (ROOT / "api" / "__init__.py").is_file() else ""
    assert "bitcoin_patterns" not in api_init
    # runtime modules live outside the excluded dirs
    for module_path in ["main.py", "api/server.py", "data/database.py", "ml/validator.py"]:
        text = (ROOT / module_path).read_text(encoding="utf-8")
        for excluded in ("scripts.", "docs.", "tests."):
            assert excluded not in text, f"{module_path} imports excluded path {excluded}"
    assert excluded_names  # noqa: PT013 - keeps linters honest about the set


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
