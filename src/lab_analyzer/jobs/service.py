"""
Сервисный слой: постановка, опрос, отмена, получение отчётов и восстановление после рестарта.

Границы транзакций:
  * постановка — одна транзакция: проверка ключа, номер попытки, вставка задания;
  * pending -> running — отдельная транзакция;
  * running -> succeeded + отчёт — одна транзакция (нет статуса без результата);
  * остальные терминальные переходы — по одной транзакции на переход.
Каждая операция открывает свою AsyncSession; сессии между задачами не делятся.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lab_analyzer.errors import SubmissionError
from lab_analyzer.hashing import stable_hash, submission_hash
from lab_analyzer.jobs.backends import AnalysisBackend
from lab_analyzer.jobs.executor import JobExecutor
from lab_analyzer.jobs.models import (
    ERROR_CANCELLED,
    ERROR_INTERNAL,
    ERROR_INTERRUPTED,
    ERROR_TIMEOUT,
    AnalysisJob,
    ExecutorClosedError,
    IdempotencyConflictError,
    JobInProgressError,
    JobStatus,
    QueueFullError,
    UnknownAnalyzerError,
)
from lab_analyzer.jobs.serialization import report_from_dict, report_to_json
from lab_analyzer.models import AnalysisContext, AnalysisReport, Submission
from lab_analyzer.registry import AnalyzerRegistry
from lab_analyzer.storage.stores import (
    JobStore,
    ReportStore,
    SubmissionStore,
    now,
    submission_row,
    to_submission,
)
from lab_analyzer.storage.tables import SubmissionRow

logger = logging.getLogger(__name__)
Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    status: str  # accepted | duplicate
    submission_id: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class StartResult:
    job: AnalysisJob
    created: bool


@dataclass(frozen=True, slots=True)
class StartJobResult:
    job: AnalysisJob


class JobService:
    def __init__(
        self,
        sessions: Sessions,
        registry: AnalyzerRegistry,
        context: AnalysisContext,
        backend: AnalysisBackend,
        *,
        concurrency_limit: int = 3,
        queue_limit: int = 100,
        job_timeout: float = 30.0,
    ) -> None:
        self._sessions = sessions
        self._registry = registry
        self._context = context
        self._backend = backend
        self._submissions = SubmissionStore()
        self._jobs = JobStore()
        self._reports = ReportStore()
        self._waiters: dict[str, asyncio.Event] = {}
        self.executor = JobExecutor(
            self._handle,
            self,
            concurrency_limit=concurrency_limit,
            queue_limit=queue_limit,
            job_timeout=job_timeout,
        )

    async def start(self) -> None:
        async with self._sessions() as session, session.begin():
            interrupted = await self._jobs.interrupt_running(session, now())
        if interrupted:
            logger.warning("Прервано рестартом заданий: %d", len(interrupted))
        self.executor.start()
        await self._refill()

    async def stop(self) -> None:
        await self.executor.stop()
        await self._backend.close()

    async def accept_submission(self, submission: Submission) -> SubmissionResult:
        digest = submission_hash(submission)
        row = submission_row(submission, digest, now())
        try:
            async with self._sessions() as session, session.begin():
                await self._submissions.add(session, row)
            return SubmissionResult("accepted", submission.submission_id, digest)
        except IntegrityError:
            pass
        async with self._sessions() as session:
            existing = await self._submissions.get(session, submission.submission_id)
        if existing is None:
            raise RuntimeError("Нарушено ограничение БД, но сдача не найдена")
        if existing.content_hash == digest:
            return SubmissionResult("duplicate", submission.submission_id, digest)
        raise SubmissionError(
            "conflict",
            "submission_id",
            "Для новой версии работы требуется новый submission_id",
        )

    async def register_submission(self, submission: Submission) -> str:
        result = await self.accept_submission(submission)
        return result.content_hash

    async def get_submission(self, submission_id: str) -> SubmissionRow | None:
        async with self._sessions() as session:
            return await self._submissions.get(session, submission_id)

    def config_hash(self, analyzer_id: str) -> str:
        """Хеш конфигурации задания: контекст ЛР 1 и версия выбранного анализатора."""
        if analyzer_id not in self._registry:
            raise UnknownAnalyzerError(f"Неизвестный анализатор: {analyzer_id!r}")
        version = self._registry.create(analyzer_id).analyzer_version
        return stable_hash(
            {"context": self._context.config_payload(), "analyzer_version": version}
        )

    def compute_config_hash(self, analyzer_id: str) -> str:
        return self.config_hash(analyzer_id)

    async def start_analysis(
        self,
        submission: SubmissionRow,
        analyzer_id: str,
        requested_by: str,
        key: str,
    ) -> StartResult:
        """
        Идемпотентная постановка. Повтор ключа с той же нагрузкой возвращает то же задание,
        с другой — IdempotencyConflictError. Переполненная очередь — QueueFullError
        """
        cfg_hash = self.config_hash(analyzer_id)

        existing = await self._find_by_key(requested_by, key)
        if existing is not None:
            return StartResult(
                self._same_payload_or_raise(existing, submission, analyzer_id, cfg_hash),
                False,
            )

        reservation = self.executor.reserve()
        try:
            async with self._sessions() as session, session.begin():
                attempt = await self._jobs.next_attempt(
                    session, submission.submission_id, analyzer_id, cfg_hash
                )
                job = AnalysisJob(
                    job_id=str(uuid4()),
                    submission_id=submission.submission_id,
                    submission_hash=submission.content_hash,
                    analyzer_id=analyzer_id,
                    config_hash=cfg_hash,
                    status=JobStatus.PENDING,
                    attempt_no=attempt,
                    created_at=now(),
                    requested_by=requested_by,
                    idempotency_key=key,
                )
                await self._jobs.insert(session, job)
        except IntegrityError:
            reservation.release()
            return await self._after_conflict(submission, analyzer_id, cfg_hash, requested_by, key)
        except BaseException:
            reservation.release()
            raise

        reservation.commit(job)
        return StartResult(job, True)

    async def submit_job(
        self,
        submission_id: str,
        analyzer_id: str,
        *,
        requested_by: str = "local",
        idempotency_key: str | None = None,
    ) -> StartJobResult:
        row = await self.get_submission(submission_id)
        if row is None:
            raise LookupError(f"Сдача {submission_id!r} не найдена")
        key = idempotency_key or str(uuid4())
        started = await self.start_analysis(row, analyzer_id, requested_by, key)
        return StartJobResult(job=started.job)

    async def _after_conflict(
        self,
        submission: SubmissionRow,
        analyzer_id: str,
        cfg_hash: str,
        requested_by: str,
        key: str,
    ) -> StartResult:
        existing = await self._find_by_key(requested_by, key)
        if existing is not None:
            return StartResult(
                self._same_payload_or_raise(existing, submission, analyzer_id, cfg_hash),
                False,
            )
        raise JobInProgressError(
            "Для этой сдачи, анализатора и конфигурации уже есть активное задание"
        )

    @staticmethod
    def _same_payload_or_raise(
        job: AnalysisJob,
        submission: SubmissionRow,
        analyzer_id: str,
        cfg_hash: str,
    ) -> AnalysisJob:
        same = (
            job.submission_id == submission.submission_id
            and job.submission_hash == submission.content_hash
            and job.analyzer_id == analyzer_id
            and job.config_hash == cfg_hash
        )
        if not same:
            raise IdempotencyConflictError("Ключ уже использован с другой нагрузкой")
        return job

    async def _find_by_key(self, requested_by: str, key: str) -> AnalysisJob | None:
        async with self._sessions() as session:
            return await self._jobs.find_by_key(session, requested_by, key)

    async def get_job(self, job_id: str) -> AnalysisJob | None:
        async with self._sessions() as session:
            return await self._jobs.get(session, job_id)

    async def poll_job(self, job_id: str) -> AnalysisJob | None:
        return await self.get_job(job_id)

    async def wait_finished(self, job_id: str, timeout: float | None = None) -> AnalysisJob:
        event = self._waiters.setdefault(job_id, asyncio.Event())
        async with asyncio.timeout(timeout):
            while True:
                event.clear()
                job = await self.get_job(job_id)
                if job is None:
                    raise LookupError(job_id)
                if job.is_terminal:
                    return job
                await event.wait()

    async def wait_for_terminal(self, job_id: str, timeout: float | None = None) -> AnalysisJob:
        return await self.wait_finished(job_id, timeout=timeout)

    def _notify(self, job_id: str) -> None:
        event = self._waiters.get(job_id)
        if event is not None:
            event.set()

    async def reports(self, submission_id: str) -> list[Any]:
        async with self._sessions() as session:
            return list(await self._reports.for_submission(session, submission_id))

    async def get_report(self, job_id: str) -> AnalysisReport | None:
        async with self._sessions() as session:
            job = await self._jobs.get(session, job_id)
            if job is None or job.status is not JobStatus.SUCCEEDED:
                return None
            row = await self._reports.for_job(session, job_id)
            if row is None:
                return None
            return report_from_dict(row.payload)

    async def cancel(self, job_id: str) -> AnalysisJob | None:
        async with self._sessions() as session, session.begin():
            cancelled = await self._jobs.transition(
                session,
                job_id,
                JobStatus.CANCELLED,
                frozenset({JobStatus.PENDING}),
                finished_at=now(),
                error_code=ERROR_CANCELLED,
                error_message="Задание отменено до старта",
            )
        if cancelled:
            self._notify(job_id)
            self.executor.cancel_pending(job_id)
            await self._refill()
        else:
            await self.executor.cancel_running(job_id)
        return await self.get_job(job_id)

    async def cancel_job(self, job_id: str) -> AnalysisJob | None:
        return await self.cancel(job_id)

    async def on_started(self, job: AnalysisJob) -> bool:
        async with self._sessions() as session, session.begin():
            return await self._jobs.transition(
                session,
                job.job_id,
                JobStatus.RUNNING,
                frozenset({JobStatus.PENDING}),
                started_at=now(),
            )

    async def on_succeeded(self, job: AnalysisJob, result: AnalysisReport) -> None:
        """Отчёт и статус succeeded фиксируются вместе или не фиксируются совсем"""
        try:
            async with self._sessions() as session, session.begin():
                moved = await self._jobs.transition(
                    session,
                    job.job_id,
                    JobStatus.SUCCEEDED,
                    frozenset({JobStatus.RUNNING}),
                    finished_at=now(),
                )
                if not moved:
                    return
                await self._reports.add(
                    session,
                    report_id=result.report_id,
                    job_id=job.job_id,
                    submission_id=job.submission_id,
                    analyzer_id=job.analyzer_id,
                    payload=report_to_json(result),
                    created_at=now(),
                )
        except Exception as exc:
            await self._finish(
                job,
                JobStatus.FAILED,
                error_code=ERROR_INTERNAL,
                error_message=f"Ошибка сохранения отчёта: {type(exc).__name__}",
            )
            return
        self._notify(job.job_id)

    async def on_failed(self, job: AnalysisJob, code: str, message: str) -> None:
        await self._finish(job, JobStatus.FAILED, error_code=code, error_message=message)

    async def on_timed_out(
        self,
        job: AnalysisJob,
        code: str = ERROR_TIMEOUT,
        message: str | None = None,
    ) -> None:
        await self._finish(
            job,
            JobStatus.TIMED_OUT,
            error_code=code,
            error_message=message or f"Превышено время {self.executor.job_timeout} с",
        )

    async def on_cancelled(
        self,
        job: AnalysisJob,
        code: str = ERROR_CANCELLED,
        message: str = "Задание отменено",
    ) -> None:
        await self._finish(
            job,
            JobStatus.CANCELLED,
            error_code=code,
            error_message=message,
        )

    async def on_interrupted(
        self,
        job: AnalysisJob,
        code: str = ERROR_INTERRUPTED,
        message: str = "Выполнение прервано остановкой сервиса",
    ) -> None:
        await self._finish(
            job,
            JobStatus.FAILED,
            error_code=code,
            error_message=message,
        )

    async def on_idle(self) -> None:
        await self._refill()

    async def _finish(self, job: AnalysisJob, status: JobStatus, **fields: Any) -> None:
        async with self._sessions() as session, session.begin():
            await self._jobs.transition(
                session,
                job.job_id,
                status,
                frozenset({JobStatus.RUNNING}),
                finished_at=now(),
                **fields,
            )
        self._notify(job.job_id)

    async def _handle(self, job: AnalysisJob) -> AnalysisReport:
        async with self._sessions() as session:
            row = await self._submissions.get(session, job.submission_id)
        if row is None:
            raise RuntimeError("Сдача задания не найдена")
        return await self._backend.run(to_submission(row), job.analyzer_id, self._context)

    async def _refill(self) -> None:
        slots = self.executor.free_queue_slots
        if slots <= 0 or self.executor.closed:
            return
        async with self._sessions() as session:
            candidates = await self._jobs.pending(session, slots + self.executor.queue_limit)
        active_or_pending_ids = {j.job_id for j in self.executor._pending} | set(
            self.executor._running_tasks.keys()
        )
        for job in candidates:
            if job.job_id in active_or_pending_ids:
                continue
            try:
                self.executor.reserve().commit(job)
            except (QueueFullError, ExecutorClosedError):
                return
