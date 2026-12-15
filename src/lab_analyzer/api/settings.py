"""Настройки из переменных окружения"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    auth_config: Path
    lab_config: Path | None = None
    concurrency_limit: int = 3
    queue_limit: int = 100
    job_timeout: float = 30.0
    backend: Literal["thread", "subprocess"] = "thread"

    @staticmethod
    def from_env() -> "Settings":
        backend = os.environ.get("LAB_BACKEND", "thread")
        if backend not in ("thread", "subprocess"):
            raise ValueError("LAB_BACKEND: thread или subprocess")
        lab_config = os.environ.get("LAB_CONFIG")
        return Settings(
            database_url=os.environ["DATABASE_URL"],
            auth_config=Path(os.environ["LAB_AUTH_CONFIG"]),
            lab_config=Path(lab_config) if lab_config else None,
            concurrency_limit=int(os.environ.get("LAB_CONCURRENCY", "3")),
            queue_limit=int(os.environ.get("LAB_QUEUE_LIMIT", "100")),
            job_timeout=float(os.environ.get("LAB_JOB_TIMEOUT", "30")),
            backend=backend,  # type: ignore[arg-type]
        )
