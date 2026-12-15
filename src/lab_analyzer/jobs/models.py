"""Модель задания анализа (AnalysisJob) и переходы статусов

Допустимые переходы:
  pending   -> running | cancelled
  running   -> succeeded | failed | timed_out | cancelled
  succeeded -> (терминальный)
  failed    -> (терминальный)
  timed_out -> (терминальный)
  cancelled -> (терминальный)
"""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Final


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"

TERMINAL_STATUSES: Final[frozenset[JobStatus]] = frozenset(
    {
        JobStatus.SUCCEEDED,
        JobStatus.FAILED,
        JobStatus.TIMED_OUT,
        JobStatus.CANCELLED,
    }
)
ACTIVE_STATUSES: Final[frozenset[JobStatus]] = frozenset(
    {
        JobStatus.PENDING,
        JobStatus.RUNNING,
    }
)

ALLOWED_TRANSITIONS: Final[dict[JobStatus, frozenset[JobStatus]]] = {
    JobStatus.PENDING: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset(
        {
            JobStatus.SUCCEEDED,
            JobStatus.FAILED,
            JobStatus.TIMED_OUT,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.TIMED_OUT: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}

ERROR_ANALYSIS: Final = "analysis_failed"
ERROR_TIMEOUT: Final = "timeout"
ERROR_CANCELLED: Final = "cancelled"
ERROR_INTERNAL: Final = "internal_error"
ERROR_INTERRUPTED: Final = "interrupted"

class JobTransitionError(ValueError):
    """Недопустимый переход статуса задания"""

class QueueFullError(RuntimeError):
    """Очередь заполнена: новое задание не принято, сдача сохранена"""

class ExecutorClosedError(RuntimeError):
    """Исполнитель остановлен или не запущен"""

class UnknownAnalyzerError(LookupError):
    """Запрошен незарегистрированный анализатор"""

class IdempotencyConflictError(RuntimeError):
    """Тот же ключ идемпотентности использован с другой нагрузкой"""

class JobInProgressError(RuntimeError):
    """Для той же сдачи, анализатора и конфигурации уже есть активное задание"""

@dataclass(frozen=True, slots=True)
class AnalysisJob:
    """Одна попытка анализа сдачи выбранным анализатором и конфигурацией"""

    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    status: JobStatus
    attempt_no: int
    created_at: datetime
    requested_by: str = ""
    idempotency_key: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None

    def transition_to(
        self,
        next_status: JobStatus,
        *,
        at: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> "AnalysisJob":
        if next_status not in ALLOWED_TRANSITIONS[self.status]:
            raise JobTransitionError(f"Переход {self.status} -> {next_status} запрещён")
        if next_status == JobStatus.RUNNING:
            return replace(
                self,
                status=next_status,
                started_at=self.started_at or at,
            )
        return replace(
            self,
            status=next_status,
            started_at=self.started_at or at,
            finished_at=at,
            error_code=error_code,
            error_message=error_message,
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES