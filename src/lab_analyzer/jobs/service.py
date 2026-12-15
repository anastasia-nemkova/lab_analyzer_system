"""
Сервисный слой постановки, опроса, отмены и получения результатов заданий.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from lab_analyzer.hashing import stable_hash, submission_hash
from lab_analyzer.jobs.backends import AnalysisBackend
from lab_analyzer.jobs.executor import JobExecutor
from lab_analyzer.jobs.models import (
    AnalysisJob,
    JobStatus,
    UnknownAnalyzerError,
)
from lab_analyzer.models import AnalysisContext, AnalysisReport, Submission
from lab_analyzer.registry import AnalyzerRegistry


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class StartJobResult:
    job: AnalysisJob


class JobService:
    def __init__(
        self,
        registry: AnalyzerRegistry,
        context: AnalysisContext,
        backend: AnalysisBackend,
        *,
        concurrency_limit: int = 3,
        queue_limit: int = 100,
        job_timeout: float = 30.0,
    ) -> None:
        self._registry = registry
        self._context = context
        self._backend = backend

        self._submissions: dict[str, tuple[Submission, str]] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._attempt_counters: dict[tuple[str, str, str], int] = {}
        self._waiters: dict[str, asyncio.Event] = {}
        self._state_lock = asyncio.Lock()

        self.executor = JobExecutor(
            self._handle_job,
            self,
            concurrency_limit=concurrency_limit,
            queue_limit=queue_limit,
            job_timeout=job_timeout,
        )

    async def start(self) -> None:
        self.executor.start()

    async def stop(self) -> None:
        await self.executor.stop()
        await self._backend.close()

    async def register_submission(self, submission: Submission) -> str:
        """Сохраняет неизменяемую сдачу в памяти и возвращает её submission_hash"""
        digest = submission_hash(submission)
        async with self._state_lock:
            if submission.submission_id not in self._submissions:
                self._submissions[submission.submission_id] = (submission, digest)
        return digest

    def get_submission(self, submission_id: str) -> Submission | None:
        entry = self._submissions.get(submission_id)
        return entry[0] if entry is not None else None

    def compute_config_hash(self, analyzer_id: str) -> str:
        if analyzer_id not in self._registry:
            raise UnknownAnalyzerError(f"Неизвестный анализатор: {analyzer_id!r}")
        analyzer = self._registry.create(analyzer_id)
        return stable_hash(
            {
                "context": self._context.config_payload(),
                "analyzer_version": analyzer.analyzer_version,
            }
        )

    async def submit_job(
        self,
        submission_id: str,
        analyzer_id: str,
    ) -> StartJobResult:
        """
        Ставит задание в очередь без запуска анализа в вызывающем потоке.
        При переполнении очереди выбрасывает QueueFullError, исходная сдача сохраняется.
        """
        cfg_hash = self.compute_config_hash(analyzer_id)
        entry = self._submissions.get(submission_id)
        if entry is None:
            raise LookupError(f"Сдача {submission_id!r} не найдена")
        _, sub_hash = entry

        reservation = self.executor.reserve()
        try:
            async with self._state_lock:
                attempt_key = (submission_id, analyzer_id, cfg_hash)
                attempt_no = self._attempt_counters.get(attempt_key, 0) + 1
                self._attempt_counters[attempt_key] = attempt_no

                job = AnalysisJob(
                    job_id=str(uuid4()),
                    submission_id=submission_id,
                    submission_hash=sub_hash,
                    analyzer_id=analyzer_id,
                    config_hash=cfg_hash,
                    status=JobStatus.PENDING,
                    attempt_no=attempt_no,
                    created_at=_utc_now(),
                )
                self._jobs[job.job_id] = job
                self._waiters.setdefault(job.job_id, asyncio.Event())
        except BaseException:
            reservation.release()
            raise

        reservation.commit(job)
        return StartJobResult(job=job)

    async def poll_job(self, job_id: str) -> AnalysisJob | None:
        """Возвращает актуальное состояние задания по job_id."""
        async with self._state_lock:
            return self._jobs.get(job_id)

    async def get_report(self, job_id: str) -> AnalysisReport | None:
        """Возвращает отчёт только если задание успешно завершено."""
        async with self._state_lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.SUCCEEDED:
                return None
            return self._reports.get(job_id)

    async def cancel_job(self, job_id: str) -> AnalysisJob | None:
        """Отменяет задание до старта или во время выполнения."""
        async with self._state_lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            if current.is_terminal:
                return current
            if current.status == JobStatus.PENDING and self.executor.cancel_pending(job_id):
                updated = current.transition_to(
                    JobStatus.CANCELLED,
                    at=_utc_now(),
                    error_code="cancelled",
                    error_message="Задание отменено до старта",
                )
                self._jobs[job_id] = updated
                self._notify_waiter(job_id)
                return updated

        await self.executor.cancel_running(job_id)
        async with self._state_lock:
            return self._jobs.get(job_id)

    async def wait_for_terminal(self, job_id: str, timeout: float | None = None) -> AnalysisJob:
        event = self._waiters.setdefault(job_id, asyncio.Event())
        async with asyncio.timeout(timeout):
            while True:
                event.clear()
                job = await self.poll_job(job_id)
                if job is None:
                    raise LookupError(f"Задание {job_id!r} не найдено")
                if job.is_terminal:
                    return job
                await event.wait()

    def _notify_waiter(self, job_id: str) -> None:
        event = self._waiters.get(job_id)
        if event is not None:
            event.set()

    async def on_started(self, job: AnalysisJob) -> bool:
        async with self._state_lock:
            current = self._jobs.get(job.job_id)
            if current is None or current.status != JobStatus.PENDING:
                return False
            self._jobs[job.job_id] = current.transition_to(JobStatus.RUNNING, at=_utc_now())
            return True

    async def on_succeeded(self, job: AnalysisJob, result: AnalysisReport) -> None:
        async with self._state_lock:
            current = self._jobs.get(job.job_id)
            if current is None or current.status != JobStatus.RUNNING:
                return
            self._reports[job.job_id] = result
            self._jobs[job.job_id] = current.transition_to(JobStatus.SUCCEEDED, at=_utc_now())
            self._notify_waiter(job.job_id)

    async def on_failed(self, job: AnalysisJob, code: str, message: str) -> None:
        await self._finish_job(job.job_id, JobStatus.FAILED, code, message)

    async def on_timed_out(self, job: AnalysisJob, code: str, message: str) -> None:
        await self._finish_job(job.job_id, JobStatus.TIMED_OUT, code, message)

    async def on_cancelled(self, job: AnalysisJob, code: str, message: str) -> None:
        await self._finish_job(job.job_id, JobStatus.CANCELLED, code, message)

    async def _finish_job(
        self,
        job_id: str,
        target_status: JobStatus,
        code: str,
        message: str,
    ) -> None:
        async with self._state_lock:
            current = self._jobs.get(job_id)
            if current is None or current.is_terminal:
                return
            self._jobs[job_id] = current.transition_to(
                target_status,
                at=_utc_now(),
                error_code=code,
                error_message=message,
            )
            self._notify_waiter(job_id)


    async def _handle_job(self, job: AnalysisJob) -> AnalysisReport:
        submission = self.get_submission(job.submission_id)
        if submission is None:
            raise LookupError(f"Сдача {job.submission_id!r} не найдена")
        return await self._backend.run(submission, job.analyzer_id, self._context)