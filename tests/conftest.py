import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Runs before every test module under pytest: keep developer .env values
# (load_dotenv) from leaking into test runs.
os.environ["SENTRY_DSN"] = ""
os.environ["ALERT_WEBHOOK_URL"] = ""
