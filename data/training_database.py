"""Supabase REST client for local ML training metadata."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import requests

from config.settings import settings


class TrainingDatabaseManager:
    """Persists local training metadata through Supabase REST API."""

    def __init__(
        self,
        supabase_url: str | None = None,
        supabase_key: str | None = None,
    ) -> None:
        self.supabase_url = (
            supabase_url or settings.SUPABASE_URL
        ).rstrip("/")

        self.supabase_key = (
            supabase_key
            or settings.SUPABASE_SERVICE_ROLE_KEY
            or settings.SUPABASE_ANON_KEY
        )

        if not self.supabase_url:
            raise RuntimeError(
                "SUPABASE_URL is required for local training metadata."
            )

        if not self.supabase_key:
            raise RuntimeError(
                "SUPABASE_SERVICE_ROLE_KEY or SUPABASE_ANON_KEY "
                "is required for local training metadata."
            )

        self.base_url = f"{self.supabase_url}/rest/v1"

    @property
    def headers(self) -> dict[str, str]:
        return {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _serialize(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()

        return value

    def save_model_training_run(self, data: dict[str, Any]) -> int:
        """Insert one training run and return its database ID."""

        payload = {
            "version": data["version"],
            "status": data["status"],
            "data_start": self._serialize(data.get("data_start")),
            "data_end": self._serialize(data.get("data_end")),
            "total_rows": data.get("total_rows", 0),
            "metrics": data.get("metrics", {}),
            "model_sha256": data.get("model_sha256"),
            "scaler_sha256": data.get("scaler_sha256"),
            "backup_path": data.get("backup_path"),
            "error": data.get("error"),
        }

        response = requests.post(
            f"{self.base_url}/model_training_runs",
            headers={
                **self.headers,
                "Prefer": "return=representation",
            },
            json=payload,
            timeout=15,
        )

        response.raise_for_status()

        rows = response.json()

        if not rows:
            raise RuntimeError(
                "Supabase returned no row after inserting training metadata."
            )

        return int(rows[0]["id"])

    def get_recent_model_training_runs(
        self,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Return the most recent training runs."""

        response = requests.get(
            f"{self.base_url}/model_training_runs",
            headers=self.headers,
            params={
                "select": (
                    "version,status,data_start,data_end,total_rows,"
                    "metrics,created_at,deployed_at,deployment_url,error"
                ),
                "order": "created_at.desc",
                "limit": limit,
            },
            timeout=15,
        )

        response.raise_for_status()

        return response.json()

    def mark_model_training_deployed(
        self,
        version: str,
        deployment_url: str,
    ) -> None:
        """Mark a training run as deployed."""

        response = requests.patch(
            f"{self.base_url}/model_training_runs",
            headers={
                **self.headers,
                "Prefer": "return=minimal",
            },
            params={
                "version": f"eq.{version}",
            },
            json={
                "status": "deployed",
                "deployment_url": deployment_url,
                "deployed_at": datetime.now(UTC).isoformat(),
            },
            timeout=15,
        )

        response.raise_for_status()